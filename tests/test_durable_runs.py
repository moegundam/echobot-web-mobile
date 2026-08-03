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


class DurableRunStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_interrupted_non_side_effect_preserves_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id="owner@example.com",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="one",
                        kind="tool",
                        side_effect=False,
                    )
                ],
            )
            lease_token = "lease-one"
            await store.claim_execution(
                run.run_id,
                owner_user_id="owner@example.com",
                lease_token=lease_token,
            )
            await store.mark_step_running(
                run.run_id,
                "one",
                owner_user_id="owner@example.com",
                lease_token=lease_token,
            )
            await store.checkpoint(
                run.run_id,
                owner_user_id="owner@example.com",
                lease_token=lease_token,
                step_id="one",
                checkpoint={"provider_cursor": "cursor-1"},
            )
            recovered = await store.interrupt_execution(
                run.run_id,
                owner_user_id="owner@example.com",
                lease_token=lease_token,
            )

            self.assertIsNotNone(recovered)
            assert recovered is not None
            self.assertEqual("interrupted", recovered.status)
            self.assertEqual("interrupted", recovered.steps[0].status)
            self.assertEqual(
                {"provider_cursor": "cursor-1"},
                recovered.checkpoint,
            )

    async def test_store_is_atomic_private_and_does_not_persist_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.sqlite3"
            store = DurableRunStore(path)

            await store.create(
                owner_user_id="owner@example.com",
                session_name="demo",
                metadata={"prompt_sha256": "a" * 64},
                steps=[
                    RunStepDefinition(
                        step_id="one",
                        kind="model",
                        payload={"profile_id": "local-fast"},
                    )
                ],
            )

            self.assertEqual(0o600, path.stat().st_mode & 0o777)
            connection = sqlite3.connect(path)
            try:
                raw = connection.execute(
                    "SELECT metadata_json FROM durable_runs"
                ).fetchone()[0]
            finally:
                connection.close()
            self.assertNotIn("raw_prompt", raw)

    async def test_owner_scope_is_enforced(self) -> None:
        store = DurableRunStore()
        run = await store.create(
            owner_user_id="owner-a",
            session_name="demo",
            steps=[RunStepDefinition(step_id="one", kind="model")],
        )

        visible = await store.get(run.run_id, owner_user_id="owner-a")
        hidden = await store.get(run.run_id, owner_user_id="owner-b")

        self.assertIsNotNone(visible)
        self.assertIsNone(hidden)


class DurableRunEngineTests(unittest.IsolatedAsyncioTestCase):
    async def test_engine_checkpoints_each_step_and_completes(self) -> None:
        store = DurableRunStore()
        calls: list[str] = []

        async def execute(_run, step):
            calls.append(step.step_id)
            return {"step": step.step_id}

        engine = DurableRunEngine(store, execute_step=execute)
        run = await engine.create_run(
            owner_user_id="owner",
            session_name="demo",
            steps=[
                RunStepDefinition(step_id="one", kind="model"),
                RunStepDefinition(step_id="two", kind="tool"),
            ],
        )

        completed = await engine.execute(run.run_id, owner_user_id="owner")

        self.assertEqual("completed", completed.status)
        self.assertEqual(["one", "two"], calls)
        self.assertEqual(
            ["completed", "completed"],
            [step.status for step in completed.steps],
        )
        self.assertEqual("two", completed.checkpoint["last_completed_step_id"])

    async def test_resume_skips_completed_idempotent_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "runs.json"
            store = DurableRunStore(path)
            calls: list[str] = []

            async def execute(_run, step):
                calls.append(step.step_id)
                if step.step_id == "two" and calls.count("two") == 1:
                    raise RuntimeError("temporary failure")
                return {"step": step.step_id, "call_count": len(calls)}

            engine = DurableRunEngine(store, execute_step=execute)
            run = await engine.create_run(
                owner_user_id="owner",
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="one",
                        kind="external",
                        idempotency_key="send:one",
                    ),
                    RunStepDefinition(step_id="two", kind="model"),
                ],
            )

            failed = await engine.execute(run.run_id, owner_user_id="owner")
            resumed = await engine.resume(run.run_id, owner_user_id="owner")

            self.assertEqual("failed", failed.status)
            self.assertEqual("completed", resumed.status)
            self.assertEqual(1, calls.count("one"))
            self.assertEqual(2, calls.count("two"))
            self.assertEqual(1, resumed.steps[0].attempts)
            self.assertEqual(2, resumed.steps[1].attempts)

    async def test_approval_step_pauses_without_executing(self) -> None:
        store = DurableRunStore()
        calls = 0
        approved = False

        async def execute(_run, _step):
            nonlocal calls
            calls += 1
            return {"ok": True}

        async def approval_checker(_run, _step):
            return approved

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
                    approval_id="approval-1",
                )
            ],
        )

        waiting = await engine.execute(run.run_id, owner_user_id="owner")
        self.assertEqual("waiting_for_approval", waiting.status)
        self.assertEqual(0, calls)

        approved = True
        completed = await engine.resume(run.run_id, owner_user_id="owner")
        self.assertEqual("completed", completed.status)
        self.assertEqual(1, calls)

    async def test_concurrent_execute_runs_step_once(self) -> None:
        store = DurableRunStore()
        calls = 0

        async def execute(_run, _step):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return {"ok": True}

        engine = DurableRunEngine(store, execute_step=execute)
        run = await engine.create_run(
            owner_user_id="owner",
            session_name="demo",
            steps=[RunStepDefinition(step_id="one", kind="model")],
        )

        first, second = await asyncio.gather(
            engine.execute(run.run_id, owner_user_id="owner"),
            engine.execute(run.run_id, owner_user_id="owner"),
        )

        self.assertEqual("completed", first.status)
        self.assertEqual("completed", second.status)
        self.assertEqual(1, calls)


if __name__ == "__main__":
    unittest.main()
