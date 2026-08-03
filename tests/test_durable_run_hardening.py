from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path

from echobot.orchestration.durable_runs import (
    DurableRunEngine,
    DurableRunStore,
    RunStepDefinition,
)


class DurableRunHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_persisted_checkpoint_result_and_error_are_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            canary = "sk-" + "proj-secret-canary-1234567890"
            completed_run = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )
            completed_lease = "lease-completed"
            await store.claim_execution(
                completed_run.run_id,
                owner_user_id="owner",
                lease_token=completed_lease,
            )
            await store.mark_step_running(
                completed_run.run_id,
                "one",
                owner_user_id="owner",
                lease_token=completed_lease,
            )
            checkpointed = await store.checkpoint(
                completed_run.run_id,
                owner_user_id="owner",
                lease_token=completed_lease,
                step_id="one",
                checkpoint={"authorization": f"Bearer {canary}", "offset": 2},
            )
            completed = await store.mark_step_completed(
                completed_run.run_id,
                "one",
                owner_user_id="owner",
                lease_token=completed_lease,
                result={"api_key": canary, "answer": "ordinary result"},
            )

            self.assertEqual(2, checkpointed.checkpoint["offset"])
            self.assertEqual("[REDACTED]", checkpointed.checkpoint["authorization"])
            self.assertEqual("ordinary result", completed.steps[0].result["answer"])
            self.assertEqual("[REDACTED]", completed.steps[0].result["api_key"])

            failed_run = await store.create(
                owner_user_id="owner",
                session_name="failed-demo",
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )
            failed_lease = "lease-failed"
            await store.claim_execution(
                failed_run.run_id,
                owner_user_id="owner",
                lease_token=failed_lease,
            )
            await store.mark_step_running(
                failed_run.run_id,
                "one",
                owner_user_id="owner",
                lease_token=failed_lease,
            )
            failed = await store.mark_step_failed(
                failed_run.run_id,
                "one",
                owner_user_id="owner",
                lease_token=failed_lease,
                error=f"Authorization: Bearer {canary}",
            )

            self.assertNotIn(canary, failed.error)
            self.assertIn("[REDACTED]", failed.error)
            connection = sqlite3.connect(path)
            try:
                persisted = " ".join(
                    str(value or "")
                    for row in connection.execute(
                        "SELECT result_json, error FROM durable_run_steps"
                    )
                    for value in row
                )
                persisted += " " + " ".join(
                    str(value or "")
                    for row in connection.execute(
                        "SELECT checkpoint_json, error FROM durable_runs"
                    )
                    for value in row
                )
            finally:
                connection.close()
            self.assertNotIn(canary, persisted)

    def _require_step_side_effect_api(self) -> None:
        annotations = getattr(RunStepDefinition, "__annotations__", {})
        if "side_effect" not in annotations:
            self.fail(
                "Expected RunStepDefinition.side_effect: bool to mark irreversible "
                "steps that must recover as unconfirmed after crash/reload."
            )

    def _require_reconcile_api(self, engine: DurableRunEngine) -> None:
        if not hasattr(engine, "reconcile_step_result"):
            self.fail(
                "Expected DurableRunEngine.reconcile_step_result(run_id, *, "
                "owner_user_id, step_id, result) for explicit side-effect "
                "reconciliation after crash recovery."
            )

    async def test_loading_tampered_step_envelope_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message": "original"},
                        idempotency_key="send:1",
                    )
                ],
            )

            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "UPDATE durable_run_steps SET side_effect = 0 "
                    "WHERE run_id = ? AND step_id = 'send'",
                    (run.run_id,),
                )
                connection.commit()
            finally:
                connection.close()

            recovered_store = DurableRunStore(path)
            with self.assertRaisesRegex(ValueError, "envelope digest"):
                await recovered_store.get(run.run_id, owner_user_id="owner")

    async def test_loading_step_without_envelope_digest_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )
            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "UPDATE durable_run_steps SET envelope_digest = '' "
                    "WHERE run_id = ?",
                    (run.run_id,),
                )
                connection.commit()
            finally:
                connection.close()

            with self.assertRaisesRegex(ValueError, "envelope digest"):
                await store.get(run.run_id, owner_user_id="owner")

    async def test_side_effect_crash_recovery_becomes_unconfirmed_and_does_not_auto_retry(
        self,
    ) -> None:
        self._require_step_side_effect_api()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message": "hello"},
                        idempotency_key="send:1",
                        side_effect=True,
                    )
                ],
            )
            lease_token = "lease-send"
            await store.claim_execution(
                run.run_id,
                owner_user_id="owner",
                lease_token=lease_token,
            )
            await store.mark_step_running(
                run.run_id,
                "send",
                owner_user_id="owner",
                lease_token=lease_token,
            )
            recovered = await store.interrupt_execution(
                run.run_id,
                owner_user_id="owner",
                lease_token=lease_token,
            )

            self.assertIsNotNone(recovered)
            assert recovered is not None
            self.assertEqual("unconfirmed", recovered.status)
            self.assertEqual(
                "unconfirmed",
                recovered.steps[0].status,
                "Interrupted side-effect steps should recover as unconfirmed, not "
                "as generic interrupted steps that can be auto-retried.",
            )

            calls = 0

            async def execute(_run, _step):
                nonlocal calls
                calls += 1
                return {"sent": True}

            engine = DurableRunEngine(store, execute_step=execute)
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                await engine.resume(run.run_id, owner_user_id="owner")
            self.assertEqual(0, calls)

    async def test_reconcile_step_result_allows_resume_without_replaying_side_effect(
        self,
    ) -> None:
        self._require_step_side_effect_api()
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message": "hello"},
                        idempotency_key="send:1",
                        side_effect=True,
                    ),
                    RunStepDefinition(step_id="respond", kind="model"),
                ],
            )
            lease_token = "lease-send"
            await store.claim_execution(
                run.run_id,
                owner_user_id="owner",
                lease_token=lease_token,
            )
            await store.mark_step_running(
                run.run_id,
                "send",
                owner_user_id="owner",
                lease_token=lease_token,
            )
            await store.interrupt_execution(
                run.run_id,
                owner_user_id="owner",
                lease_token=lease_token,
            )
            calls: list[str] = []

            async def execute(_run, step):
                calls.append(step.step_id)
                return {"step": step.step_id}

            engine = DurableRunEngine(store, execute_step=execute)
            self._require_reconcile_api(engine)

            canary = "sk-" + "proj-reconcile-canary-1234567890"
            reconciled = await engine.reconcile_step_result(
                run.run_id,
                owner_user_id="owner",
                step_id="send",
                result={
                    "sent": True,
                    "provider_message_id": "msg-1",
                    "api_key": canary,
                },
            )
            completed = await engine.resume(run.run_id, owner_user_id="owner")

            self.assertEqual("completed", completed.status)
            self.assertEqual(["respond"], calls)
            self.assertEqual("completed", completed.steps[0].status)
            self.assertEqual("completed", completed.steps[1].status)
            self.assertFalse(completed.steps[0].replayed)
            self.assertTrue(completed.steps[0].reconciled)
            self.assertEqual("[REDACTED]", reconciled.steps[0].result["api_key"])
            connection = sqlite3.connect(path)
            try:
                persisted_result = connection.execute(
                    "SELECT result_json FROM durable_run_steps "
                    "WHERE run_id = ? AND step_id = 'send'",
                    (run.run_id,),
                ).fetchone()[0]
            finally:
                connection.close()
            self.assertNotIn(canary, persisted_result)

    async def test_oversized_step_payload_is_rejected(self) -> None:
        store = DurableRunStore()
        oversized_text = "x" * (70 * 1024)

        with self.assertRaisesRegex(ValueError, "exceeds 65536 bytes"):
            await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="one",
                        kind="tool",
                        payload={"blob": oversized_text},
                    )
                ],
            )

    async def test_unknown_step_kind_defaults_to_side_effect(self) -> None:
        store = DurableRunStore()
        run = await store.create(
            owner_user_id="owner",
            session_name="demo",
            steps=[RunStepDefinition(step_id="one", kind="future_operation")],
        )

        self.assertTrue(run.steps[0].side_effect)

    async def test_oversized_step_identifiers_are_rejected(self) -> None:
        for field_name, definition in (
            (
                "idempotency_key",
                RunStepDefinition(
                    step_id="one",
                    kind="tool",
                    idempotency_key="x" * 129,
                ),
            ),
            (
                "approval_id",
                RunStepDefinition(
                    step_id="one",
                    kind="tool",
                    approval_id="x" * 129,
                ),
            ),
        ):
            with self.subTest(field_name=field_name):
                with self.assertRaisesRegex(ValueError, field_name):
                    await DurableRunStore().create(
                        owner_user_id="owner",
                        session_name="demo",
                        steps=[definition],
                    )

    async def test_sqlite_transaction_failure_rolls_back_partial_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            first = await store.create(
                owner_user_id="owner",
                session_name="demo",
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )

            def fail_after_update(connection: sqlite3.Connection) -> None:
                connection.execute(
                    "UPDATE durable_runs SET session_name = 'corrupted' "
                    "WHERE run_id = ?",
                    (first.run_id,),
                )
                raise OSError("simulated transaction failure")

            with self.assertRaisesRegex(OSError, "simulated transaction failure"):
                await asyncio.to_thread(store._database.write, fail_after_update)

            recovered = await store.get(first.run_id, owner_user_id="owner")

            self.assertIsNotNone(recovered)
            assert recovered is not None
            self.assertEqual("demo", recovered.session_name)

            visible = await store.list_runs(owner_user_id="owner")
            self.assertEqual([first.run_id], [item.run_id for item in visible])

    async def test_approval_readiness_failure_does_not_execute_step(self) -> None:
        store = DurableRunStore()
        calls = 0

        async def execute(_run, _step):
            nonlocal calls
            calls += 1
            return {"ok": True}

        async def approval_checker(_run, _step):
            raise OSError("approval store unavailable")

        engine = DurableRunEngine(
            store,
            execute_step=execute,
            approval_checker=approval_checker,
        )
        run = await engine.create_run(
            owner_user_id="owner",
            session_name="demo",
            steps=[
                RunStepDefinition(
                    step_id="write",
                    kind="tool",
                    requires_approval=True,
                )
            ],
        )

        failed = await engine.execute(run.run_id, owner_user_id="owner")

        self.assertEqual("failed", failed.status)
        self.assertIn("Approval readiness check failed", failed.error)
        self.assertEqual(0, calls)

    async def test_same_process_non_side_effect_interruption_can_resume(self) -> None:
        class SimulatedCrash(BaseException):
            pass

        store = DurableRunStore()
        calls = 0

        async def execute(_run, _step):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SimulatedCrash()
            return {"ok": True}

        engine = DurableRunEngine(store, execute_step=execute)
        run = await engine.create_run(
            owner_user_id="owner",
            session_name="demo",
            steps=[
                RunStepDefinition(
                    step_id="compute",
                    kind="model",
                    side_effect=False,
                )
            ],
        )

        with self.assertRaises(SimulatedCrash):
            await engine.execute(run.run_id, owner_user_id="owner")
        completed = await engine.resume(run.run_id, owner_user_id="owner")

        self.assertEqual("completed", completed.status)
        self.assertEqual(2, calls)
        self.assertEqual(2, completed.steps[0].attempts)


if __name__ == "__main__":
    unittest.main()
