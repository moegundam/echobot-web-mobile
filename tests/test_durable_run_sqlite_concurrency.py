from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from echobot.orchestration.durable_runs import (
    DurableRunEngine,
    DurableRunStore,
    RunStepDefinition,
)


OWNER = "owner@example.com"


class DurableRunSQLiteContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_store_operations_require_owner_scope(self) -> None:
        methods = (
            "create",
            "get",
            "list_runs",
            "claim_execution",
            "renew_execution",
            "mark_step_running",
            "checkpoint",
            "mark_step_completed",
            "mark_step_failed",
            "mark_step_unconfirmed",
            "mark_waiting_for_approval",
            "reconcile_step",
            "mark_completed",
            "interrupt_execution",
            "prune_completed",
        )

        missing_or_optional: list[str] = []
        for method_name in methods:
            parameter = inspect.signature(
                getattr(DurableRunStore, method_name)
            ).parameters.get("owner_user_id")
            if parameter is None or parameter.default is not inspect.Parameter.empty:
                missing_or_optional.append(method_name)

        self.assertEqual(
            [],
            missing_or_optional,
            "Every public read and mutation must require owner_user_id; "
            f"missing or optional on: {missing_or_optional}",
        )

    async def test_two_engines_cannot_execute_same_side_effect_twice(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            first_store = DurableRunStore(path)
            second_store = DurableRunStore(path)
            calls = 0

            async def execute(_run, _step):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.05)
                return {"provider_message_id": "message-1"}

            first_engine = DurableRunEngine(first_store, execute_step=execute)
            second_engine = DurableRunEngine(second_store, execute_step=execute)
            run = await first_engine.create_run(
                owner_user_id=OWNER,
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message_ref": "message-1"},
                        idempotency_key="telegram:message-1",
                        side_effect=True,
                    )
                ],
            )

            first, second = await asyncio.gather(
                first_engine.execute(run.run_id, owner_user_id=OWNER),
                second_engine.execute(run.run_id, owner_user_id=OWNER),
            )

            self.assertEqual("completed", first.status)
            self.assertEqual("completed", second.status)
            self.assertEqual(1, calls)

    async def test_duplicate_idempotency_keys_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DurableRunStore(Path(temp_dir) / "durable-runs.sqlite3")

            with self.assertRaisesRegex(ValueError, "idempotency"):
                await store.create(
                    owner_user_id=OWNER,
                    session_name="demo",
                    steps=[
                        RunStepDefinition(
                            step_id="send-one",
                            kind="external",
                            idempotency_key="send:duplicate",
                            side_effect=True,
                        ),
                        RunStepDefinition(
                            step_id="send-two",
                            kind="external",
                            idempotency_key="send:duplicate",
                            side_effect=True,
                        ),
                    ],
                )

    async def test_expired_side_effect_lease_requires_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id=OWNER,
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message_ref": "message-1"},
                        idempotency_key="send:1",
                        side_effect=True,
                    )
                ],
            )
            await store.claim_execution(
                run.run_id,
                owner_user_id=OWNER,
                lease_token="old-worker",
            )
            await store.mark_step_running(
                run.run_id,
                "send",
                owner_user_id=OWNER,
                lease_token="old-worker",
            )
            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "UPDATE durable_runs SET lease_expires_at = ? WHERE run_id = ?",
                    ("2000-01-01T00:00:00+00:00", run.run_id),
                )
                connection.commit()
            finally:
                connection.close()

            recovered = await store.claim_execution(
                run.run_id,
                owner_user_id=OWNER,
                lease_token="new-worker",
            )

            self.assertEqual("unconfirmed", recovered.status)
            self.assertEqual("unconfirmed", recovered.steps[0].status)

    async def test_expired_side_effect_lease_cannot_be_reused_by_same_token(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id=OWNER,
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        idempotency_key="send:1",
                        side_effect=True,
                    )
                ],
            )
            await store.claim_execution(
                run.run_id,
                owner_user_id=OWNER,
                lease_token="old-worker",
            )
            await store.mark_step_running(
                run.run_id,
                "send",
                owner_user_id=OWNER,
                lease_token="old-worker",
            )
            connection = sqlite3.connect(path)
            try:
                connection.execute(
                    "UPDATE durable_runs SET lease_expires_at = ? WHERE run_id = ?",
                    ("2000-01-01T00:00:00+00:00", run.run_id),
                )
                connection.commit()
            finally:
                connection.close()

            recovered = await store.claim_execution(
                run.run_id,
                owner_user_id=OWNER,
                lease_token="old-worker",
            )

            self.assertEqual("unconfirmed", recovered.status)
            self.assertEqual("unconfirmed", recovered.steps[0].status)

    async def test_tampered_immutable_step_envelope_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            store = DurableRunStore(path)
            run = await store.create(
                owner_user_id=OWNER,
                session_name="demo",
                steps=[
                    RunStepDefinition(
                        step_id="send",
                        kind="external",
                        payload={"message_ref": "message-1"},
                        idempotency_key="send:1",
                        requires_approval=True,
                        approval_id="approval-1",
                        side_effect=True,
                    )
                ],
            )

            self._tamper_step_envelope(path, run.run_id)

            recovered_store = DurableRunStore(path)
            with self.assertRaisesRegex(ValueError, "(envelope|digest|integrity)"):
                await recovered_store.get(run.run_id, owner_user_id=OWNER)

    async def test_sensitive_metadata_keys_are_rejected(self) -> None:
        sensitive_keys = (
            "raw_prompt",
            "api_key",
            "openai_api_key",
            "token",
            "authorization",
        )
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            store = DurableRunStore(path)

            for key in sensitive_keys:
                with self.subTest(key=key):
                    with self.assertRaisesRegex(
                        ValueError,
                        "(sensitive|metadata|secret)",
                    ):
                        await store.create(
                            owner_user_id=OWNER,
                            session_name=f"demo-{key}",
                            metadata={key: "must-not-be-persisted"},
                            steps=[
                                RunStepDefinition(
                                    step_id="one",
                                    kind="model",
                                )
                            ],
                        )

            with self.assertRaisesRegex(ValueError, "sensitive"):
                await store.create(
                    owner_user_id=OWNER,
                    session_name="nested-secret",
                    metadata={"provider": {"bot_token": "secret"}},
                    steps=[RunStepDefinition(step_id="one", kind="model")],
                )

            allowed = await store.create(
                owner_user_id=OWNER,
                session_name="safe-references",
                metadata={
                    "prompt_sha256": "a" * 64,
                    "provider_secret_ref": "keyring:provider/demo",
                    "api_key_configured": True,
                },
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )
            self.assertEqual("safe-references", allowed.session_name)

    async def test_non_sqlite_existing_files_fail_closed(self) -> None:
        invalid_contents = (
            b"not a database",
            json.dumps({"version": 1, "runs": []}).encode("utf-8"),
        )
        for index, content in enumerate(invalid_contents):
            with self.subTest(index=index), tempfile.TemporaryDirectory() as temp_dir:
                path = Path(temp_dir) / "durable-runs.sqlite3"
                path.write_bytes(content)

                with self.assertRaises((ValueError, sqlite3.DatabaseError)):
                    DurableRunStore(path)

    async def test_database_file_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "durable-runs.sqlite3"
            store = DurableRunStore(path)
            await store.create(
                owner_user_id=OWNER,
                session_name="demo",
                steps=[RunStepDefinition(step_id="one", kind="model")],
            )

            self.assertEqual(0o600, path.stat().st_mode & 0o777)

    def _tamper_step_envelope(self, path: Path, run_id: str) -> None:
        connection = sqlite3.connect(path)
        try:
            tables = [
                row[0]
                for row in connection.execute(
                    "select name from sqlite_master "
                    "where type = 'table' and name not like 'sqlite_%'"
                )
            ]
            for table in tables:
                columns = {
                    row[1]
                    for row in connection.execute(
                        f'pragma table_info("{table}")'
                    )
                }
                if {"run_id", "kind", "side_effect"} <= columns:
                    cursor = connection.execute(
                        f'update "{table}" set side_effect = 0 '
                        "where run_id = ?",
                        (run_id,),
                    )
                    if cursor.rowcount:
                        connection.commit()
                        return

                for column in (
                    "steps_json",
                    "steps",
                    "step_json",
                    "envelope_json",
                ):
                    if "run_id" not in columns or column not in columns:
                        continue
                    row = connection.execute(
                        f'select "{column}" from "{table}" where run_id = ?',
                        (run_id,),
                    ).fetchone()
                    if row is None:
                        continue
                    payload = json.loads(row[0])
                    steps = payload if isinstance(payload, list) else [payload]
                    steps[0]["requires_approval"] = False
                    replacement = steps if isinstance(payload, list) else steps[0]
                    connection.execute(
                        f'update "{table}" set "{column}" = ? where run_id = ?',
                        (
                            json.dumps(replacement, ensure_ascii=False),
                            run_id,
                        ),
                    )
                    connection.commit()
                    return
        finally:
            connection.close()

        self.fail(
            "Could not locate a persisted immutable step envelope in SQLite"
        )


if __name__ == "__main__":
    unittest.main()
