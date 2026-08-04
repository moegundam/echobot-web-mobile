from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from echobot.models import ToolCall
from echobot.tools import BaseTool, ToolRegistry
from echobot.tools.approvals import (
    ApprovalRequestStore,
    ApprovalValidationError,
    tool_arguments_sha256,
)
from echobot.tools.policy import (
    ToolDescriptor,
    ToolExecutionContext,
    ToolPermission,
    ToolPolicy,
    ToolPolicyOutcome,
    ToolRisk,
)


class RecordingTool(BaseTool):
    name = "record"
    description = "Record a test invocation."
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "additionalProperties": False,
    }

    def __init__(self, descriptor: ToolDescriptor | None = None) -> None:
        self.tool_descriptor = descriptor
        self.calls: list[dict[str, Any]] = []

    async def run(self, arguments: dict[str, Any]):
        self.calls.append(dict(arguments))
        return {"recorded": arguments}


def _context(**overrides: Any) -> ToolExecutionContext:
    values: dict[str, Any] = {
        "user_id": "operator@example.com",
        "access_role": "operator",
        "session_name": "demo",
        "run_id": "run-001",
        "step_id": "1",
        "route_mode": "force_agent",
    }
    values.update(overrides)
    return ToolExecutionContext(**values)


def _descriptor(
    *,
    risk: ToolRisk,
    permissions: frozenset[ToolPermission] = frozenset(),
) -> ToolDescriptor:
    return ToolDescriptor(
        name="record",
        risk=risk,
        permissions=permissions,
        source="test",
    )


class ToolPolicyTests(unittest.TestCase):
    def test_arguments_digest_is_stable_across_json_key_order(self) -> None:
        first = tool_arguments_sha256({"alpha": 1, "beta": {"x": True}})
        second = tool_arguments_sha256({"beta": {"x": True}, "alpha": 1})

        self.assertEqual(first, second)

    def test_operator_can_use_classified_read_tool(self) -> None:
        decision = ToolPolicy().evaluate(
            _descriptor(risk=ToolRisk.READ),
            _context(),
        )

        self.assertEqual(ToolPolicyOutcome.ALLOW, decision.outcome)

    def test_chat_only_and_user_contexts_cannot_use_tools(self) -> None:
        descriptor = _descriptor(risk=ToolRisk.READ)

        chat_only = ToolPolicy().evaluate(
            descriptor,
            _context(route_mode="chat_only"),
        )
        user = ToolPolicy().evaluate(
            descriptor,
            _context(access_role="user"),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, chat_only.outcome)
        self.assertEqual(ToolPolicyOutcome.DENY, user.outcome)

    def test_unclassified_tools_fail_closed(self) -> None:
        decision = ToolPolicy().evaluate(
            _descriptor(risk=ToolRisk.UNCLASSIFIED),
            _context(access_role="admin"),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)
        self.assertIn("classified", decision.reason.lower())

    def test_invalid_runtime_risk_value_fails_closed(self) -> None:
        descriptor = ToolDescriptor(
            name="record",
            risk="bogus",  # type: ignore[arg-type]
            source="external",
        )

        decision = ToolPolicy().evaluate(descriptor, _context(access_role="admin"))

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)
        self.assertIn("invalid", decision.reason.lower())

    def test_permission_risk_floor_cannot_be_downgraded(self) -> None:
        descriptor = ToolDescriptor(
            name="record",
            risk=ToolRisk.READ,
            permissions=frozenset({ToolPermission.EXECUTE_COMMAND}),
            source="external",
        )

        decision = ToolPolicy().evaluate(descriptor, _context(access_role="admin"))

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)
        self.assertIn("risk", decision.reason.lower())

    def test_write_and_external_tools_require_approval(self) -> None:
        policy = ToolPolicy()

        write = policy.evaluate(_descriptor(risk=ToolRisk.WRITE), _context())
        external = policy.evaluate(
            _descriptor(
                risk=ToolRisk.EXTERNAL,
                permissions=frozenset({ToolPermission.NETWORK_PUBLIC}),
            ),
            _context(),
        )

        self.assertEqual(ToolPolicyOutcome.REQUIRE_APPROVAL, write.outcome)
        self.assertEqual(ToolPolicyOutcome.REQUIRE_APPROVAL, external.outcome)

    def test_privacy_mode_blocks_network_even_for_admin(self) -> None:
        decision = ToolPolicy().evaluate(
            _descriptor(
                risk=ToolRisk.EXTERNAL,
                permissions=frozenset({ToolPermission.NETWORK_PUBLIC}),
            ),
            _context(access_role="admin", privacy_mode=True),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)
        self.assertIn("privacy", decision.reason.lower())

    def test_privacy_mode_blocks_mcp_even_without_network_permission(self) -> None:
        decision = ToolPolicy().evaluate(
            _descriptor(
                risk=ToolRisk.EXTERNAL,
                permissions=frozenset({ToolPermission.CALL_MCP}),
            ),
            _context(access_role="admin", privacy_mode=True),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)
        self.assertIn("privacy", decision.reason.lower())

    def test_system_tool_requires_explicit_runtime_enablement(self) -> None:
        descriptor = _descriptor(
            risk=ToolRisk.SYSTEM,
            permissions=frozenset({ToolPermission.EXECUTE_COMMAND}),
        )

        disabled = ToolPolicy().evaluate(
            descriptor,
            _context(access_role="admin"),
        )
        enabled = ToolPolicy().evaluate(
            descriptor,
            _context(access_role="admin", allow_system_tools=True),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, disabled.outcome)
        self.assertEqual(ToolPolicyOutcome.REQUIRE_APPROVAL, enabled.outcome)

        operator = ToolPolicy().evaluate(
            descriptor,
            _context(access_role="operator", allow_system_tools=True),
        )
        self.assertEqual(ToolPolicyOutcome.DENY, operator.outcome)

    def test_scheduled_run_cannot_pause_for_user_input(self) -> None:
        decision = ToolPolicy().evaluate(
            _descriptor(
                risk=ToolRisk.READ,
                permissions=frozenset({ToolPermission.REQUEST_USER_INPUT}),
            ),
            _context(scheduled_context=True),
        )

        self.assertEqual(ToolPolicyOutcome.DENY, decision.outcome)


class ToolPolicyRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_policy_filters_denied_tools_from_llm_catalog(self) -> None:
        read_tool = RecordingTool(_descriptor(risk=ToolRisk.READ))
        unclassified_tool = RecordingTool()
        unclassified_tool.name = "unknown"
        unclassified_tool.parameters = dict(RecordingTool.parameters)
        registry = ToolRegistry(
            [read_tool, unclassified_tool],
            policy=ToolPolicy(),
            execution_context=_context(),
        )

        self.assertEqual(
            ["record"],
            [tool.name for tool in registry.to_llm_tools()],
        )

    async def test_legacy_registry_keeps_unclassified_tool_visible(self) -> None:
        registry = ToolRegistry([RecordingTool()])

        self.assertEqual(["record"], [tool.name for tool in registry.to_llm_tools()])

    async def test_unclassified_tool_is_not_executed(self) -> None:
        tool = RecordingTool()
        registry = ToolRegistry(
            [tool],
            policy=ToolPolicy(),
            execution_context=_context(access_role="admin"),
        )

        result = await registry.execute(
            ToolCall(id="call-1", name="record", arguments='{"value":"x"}')
        )

        self.assertTrue(result.is_error)
        self.assertEqual([], tool.calls)
        self.assertIn("classified", result.content.lower())

    async def test_approval_is_bound_to_arguments_and_consumed_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.sqlite3")
            tool = RecordingTool(_descriptor(risk=ToolRisk.WRITE))
            base_context = _context()
            registry = ToolRegistry(
                [tool],
                policy=ToolPolicy(),
                execution_context=base_context,
                approval_store=store,
            )
            call = ToolCall(
                id="call-1",
                name="record",
                arguments='{"value":"approved"}',
            )

            pending = await registry.execute(call)

            self.assertFalse(pending.is_error)
            self.assertIsNotNone(pending.control)
            assert pending.control is not None
            self.assertEqual("waiting_for_approval", pending.control.status)
            approval_id = str(pending.control.metadata["approval_id"])
            self.assertEqual([], tool.calls)

            await store.approve(
                approval_id,
                actor_user_id=base_context.user_id,
                actor_role="operator",
            )
            approved_registry = registry.with_execution_context(
                base_context.with_approval(approval_id)
            )
            executed = await approved_registry.execute(call)

            self.assertFalse(executed.is_error)
            self.assertEqual([{"value": "approved"}], tool.calls)

            replay = await approved_registry.execute(call)
            self.assertTrue(replay.is_error)
            self.assertEqual(1, len(tool.calls))
            self.assertIn("consumed", replay.content.lower())

    async def test_approval_rejects_changed_arguments_and_cross_scope_use(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.sqlite3")
            tool = RecordingTool(_descriptor(risk=ToolRisk.WRITE))
            context = _context()
            registry = ToolRegistry(
                [tool],
                policy=ToolPolicy(),
                execution_context=context,
                approval_store=store,
            )
            original = ToolCall(
                id="call-1",
                name="record",
                arguments='{"value":"original"}',
            )
            pending = await registry.execute(original)
            assert pending.control is not None
            approval_id = str(pending.control.metadata["approval_id"])
            await store.approve(
                approval_id,
                actor_user_id=context.user_id,
                actor_role="operator",
            )

            changed = await registry.with_execution_context(
                context.with_approval(approval_id)
            ).execute(
                ToolCall(
                    id="call-1",
                    name="record",
                    arguments='{"value":"changed"}',
                )
            )
            cross_session = await registry.with_execution_context(
                _context(session_name="other", approval_id=approval_id)
            ).execute(original)
            cross_step = await registry.with_execution_context(
                _context(step_id="2", approval_id=approval_id)
            ).execute(original)

            self.assertTrue(changed.is_error)
            self.assertTrue(cross_session.is_error)
            self.assertTrue(cross_step.is_error)
            self.assertEqual([], tool.calls)

    async def test_concurrent_store_instances_consume_approval_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            first_store = ApprovalRequestStore(path)
            second_store = ApprovalRequestStore(path)
            context = _context()
            request = await first_store.create(
                context=context,
                tool_call_id="call-1",
                tool_name="record",
                arguments_sha256="a" * 64,
            )
            await first_store.approve(
                request.approval_id,
                actor_user_id=context.user_id,
                actor_role="operator",
            )

            results = await asyncio.gather(
                first_store.consume(
                    request.approval_id,
                    context=context,
                    tool_call_id="call-1",
                    tool_name="record",
                    arguments_sha256="a" * 64,
                ),
                second_store.consume(
                    request.approval_id,
                    context=context,
                    tool_call_id="call-1",
                    tool_name="record",
                    arguments_sha256="a" * 64,
                ),
                return_exceptions=True,
            )

            consumed = [
                result
                for result in results
                if not isinstance(result, Exception)
            ]
            rejected = [result for result in results if isinstance(result, Exception)]
            self.assertEqual(1, len(consumed))
            self.assertEqual("consumed", consumed[0].status)
            self.assertEqual(1, len(rejected))
            self.assertIsInstance(rejected[0], ValueError)
            self.assertIn("consumed", str(rejected[0]).lower())

    async def test_approval_store_without_path_remains_in_memory(self) -> None:
        store = ApprovalRequestStore()
        context = _context()
        request = await store.create(
            context=context,
            tool_call_id="call-1",
            tool_name="record",
            arguments_sha256="a" * 64,
        )
        await store.approve(
            request.approval_id,
            actor_user_id=context.user_id,
            actor_role="operator",
        )

        consumed = await store.consume(
            request.approval_id,
            context=context,
            tool_call_id="call-1",
            tool_name="record",
            arguments_sha256="a" * 64,
        )

        self.assertEqual("consumed", consumed.status)
        persisted = await store.get(
            request.approval_id,
            user_id=context.user_id,
        )
        self.assertEqual("consumed", persisted.status if persisted else "")

    async def test_approval_reads_require_and_enforce_owner_scope(self) -> None:
        store = ApprovalRequestStore()
        context = _context()
        request = await store.create(
            context=context,
            tool_call_id="call-1",
            tool_name="record",
            arguments_sha256="a" * 64,
        )

        self.assertIsNone(
            await store.get(
                request.approval_id,
                user_id="different-user@example.com",
            )
        )
        self.assertEqual(
            [],
            await store.list_requests(user_id="different-user@example.com"),
        )
        with self.assertRaisesRegex(ValueError, "user_id is required"):
            await store.get(request.approval_id, user_id="")
        with self.assertRaisesRegex(ValueError, "user_id is required"):
            await store.list_requests(user_id="")

    async def test_invalidate_orphaned_rejects_pending_and_approved(self) -> None:
        now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

        def clock() -> datetime:
            return now

        store = ApprovalRequestStore(now_factory=clock)
        context = _context()
        pending = await store.create(
            context=context,
            tool_call_id="call-pending",
            tool_name="record",
            arguments_sha256="a" * 64,
        )
        now = now + timedelta(seconds=1)

        invalidated_pending = await store.invalidate_orphaned(
            pending.approval_id,
            user_id=context.user_id,
        )

        self.assertEqual("rejected", invalidated_pending.status)
        self.assertEqual("system:orphaned-session", invalidated_pending.approved_by)
        self.assertEqual("2026-08-03T00:00:01+00:00", invalidated_pending.updated_at)

        repeated = await store.invalidate_orphaned(
            pending.approval_id,
            user_id=context.user_id,
        )
        self.assertEqual(invalidated_pending, repeated)

        approved = await store.create(
            context=context,
            tool_call_id="call-approved",
            tool_name="record",
            arguments_sha256="b" * 64,
        )
        await store.approve(
            approved.approval_id,
            actor_user_id=context.user_id,
            actor_role="operator",
        )
        now = now + timedelta(seconds=1)

        invalidated_approved = await store.invalidate_orphaned(
            approved.approval_id,
            user_id=context.user_id,
        )

        self.assertEqual("rejected", invalidated_approved.status)
        self.assertEqual("system:orphaned-session", invalidated_approved.approved_by)
        self.assertEqual("2026-08-03T00:00:02+00:00", invalidated_approved.updated_at)
        await store.close()

    async def test_invalidate_orphaned_fails_closed_for_consumed_and_expired(
        self,
    ) -> None:
        now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

        def clock() -> datetime:
            return now

        store = ApprovalRequestStore(ttl_seconds=60, now_factory=clock)
        context = _context()
        consumed = await store.create(
            context=context,
            tool_call_id="call-consumed",
            tool_name="record",
            arguments_sha256="a" * 64,
        )
        await store.approve(
            consumed.approval_id,
            actor_user_id=context.user_id,
            actor_role="operator",
        )
        await store.consume(
            consumed.approval_id,
            context=context,
            tool_call_id="call-consumed",
            tool_name="record",
            arguments_sha256="a" * 64,
        )

        with self.assertRaisesRegex(ApprovalValidationError, "consumed"):
            await store.invalidate_orphaned(
                consumed.approval_id,
                user_id=context.user_id,
            )

        expired = await store.create(
            context=context,
            tool_call_id="call-expired",
            tool_name="record",
            arguments_sha256="b" * 64,
        )
        now = now + timedelta(seconds=61)

        with self.assertRaisesRegex(ApprovalValidationError, "expired"):
            await store.invalidate_orphaned(
                expired.approval_id,
                user_id=context.user_id,
            )

        persisted_expired = await store.get(
            expired.approval_id,
            user_id=context.user_id,
        )
        self.assertEqual(
            "expired",
            persisted_expired.status if persisted_expired else "",
        )
        await store.close()

    async def test_invalidate_orphaned_fails_closed_for_user_rejection(self) -> None:
        store = ApprovalRequestStore()
        context = _context()
        request = await store.create(
            context=context,
            tool_call_id="call-rejected",
            tool_name="record",
            arguments_sha256="a" * 64,
        )
        rejected = await store.reject(
            request.approval_id,
            actor_user_id=context.user_id,
            actor_role="operator",
        )

        with self.assertRaisesRegex(ApprovalValidationError, "already rejected"):
            await store.invalidate_orphaned(
                request.approval_id,
                user_id=context.user_id,
            )

        self.assertEqual("rejected", rejected.status)
        self.assertEqual(context.user_id, rejected.approved_by)
        await store.close()

    async def test_invalidate_orphaned_requires_owner_scope(self) -> None:
        store = ApprovalRequestStore()
        context = _context()
        request = await store.create(
            context=context,
            tool_call_id="call-owner",
            tool_name="record",
            arguments_sha256="a" * 64,
        )

        with self.assertRaisesRegex(ApprovalValidationError, "different user"):
            await store.invalidate_orphaned(
                request.approval_id,
                user_id="other@example.com",
            )

        unchanged = await store.get(
            request.approval_id,
            user_id=context.user_id,
        )
        self.assertEqual("pending", unchanged.status if unchanged else "")
        await store.close()

    async def test_approval_store_persists_without_raw_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            store = ApprovalRequestStore(path)
            tool = RecordingTool(_descriptor(risk=ToolRisk.WRITE))
            context = _context()
            registry = ToolRegistry(
                [tool],
                policy=ToolPolicy(),
                execution_context=context,
                approval_store=store,
            )

            pending = await registry.execute(
                ToolCall(
                    id="call-secret",
                    name="record",
                    arguments='{"value":"must-not-be-persisted"}',
                )
            )

            assert pending.control is not None
            approval_id = str(pending.control.metadata["approval_id"])
            reloaded = ApprovalRequestStore(path)
            request = await reloaded.get(
                approval_id,
                user_id=context.user_id,
            )
            raw_database = path.read_bytes()
            with sqlite3.connect(path) as database:
                columns = [
                    row[1]
                    for row in database.execute(
                        "PRAGMA table_info(approval_requests)"
                    )
                ]
                persisted_hash = database.execute(
                    "SELECT arguments_sha256 FROM approval_requests "
                    "WHERE approval_id = ?",
                    (approval_id,),
                ).fetchone()

            self.assertIsNotNone(request)
            self.assertNotIn(b"must-not-be-persisted", raw_database)
            self.assertEqual(64, len(request.arguments_sha256 if request else ""))
            self.assertNotIn("arguments", columns)
            self.assertIn("arguments_sha256", columns)
            self.assertEqual((request.arguments_sha256,), persisted_hash)
            self.assertEqual(0o600, path.stat().st_mode & 0o777)

    async def test_approval_database_wal_and_shm_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            store = ApprovalRequestStore(path)
            context = _context()
            request = await store.create(
                context=context,
                tool_call_id="call-1",
                tool_name="record",
                arguments_sha256="a" * 64,
            )
            reader = await asyncio.to_thread(
                sqlite3.connect,
                path,
                check_same_thread=False,
            )
            try:
                await asyncio.to_thread(reader.execute, "PRAGMA journal_mode=WAL")
                await asyncio.to_thread(reader.execute, "BEGIN")
                await asyncio.to_thread(
                    reader.execute,
                    "SELECT approval_id FROM approval_requests",
                )
                await store.approve(
                    request.approval_id,
                    actor_user_id=context.user_id,
                    actor_role="operator",
                )

                database_files = [
                    path,
                    Path(f"{path}-wal"),
                    Path(f"{path}-shm"),
                ]
                self.assertTrue(all(item.exists() for item in database_files))
                self.assertEqual(
                    [0o600, 0o600, 0o600],
                    [item.stat().st_mode & 0o777 for item in database_files],
                )
            finally:
                await asyncio.to_thread(reader.close)

    async def test_legacy_json_approval_store_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            legacy_payload = b'{"version":1,"approvals":[]}\n'
            path.write_bytes(legacy_payload)
            store = ApprovalRequestStore(path)

            with self.assertRaisesRegex(ValueError, "SQLite"):
                await store.get("missing", user_id=_context().user_id)

            self.assertEqual(legacy_payload, path.read_bytes())

    async def test_approval_expires_and_stays_expired_after_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

            def clock() -> datetime:
                return now

            path = Path(temp_dir) / "approvals.sqlite3"
            store = ApprovalRequestStore(
                path,
                ttl_seconds=60,
                now_factory=clock,
            )
            context = _context()
            request = await store.create(
                context=context,
                tool_call_id="call-1",
                tool_name="record",
                arguments_sha256="a" * 64,
            )
            await store.approve(
                request.approval_id,
                actor_user_id=context.user_id,
                actor_role="operator",
            )
            now = now + timedelta(seconds=61)

            with self.assertRaisesRegex(ValueError, "expired"):
                await store.consume(
                    request.approval_id,
                    context=context,
                    tool_call_id="call-1",
                    tool_name="record",
                    arguments_sha256="a" * 64,
                )

            reloaded = ApprovalRequestStore(path)
            expired = await reloaded.get(
                request.approval_id,
                user_id=context.user_id,
            )
            self.assertEqual("expired", expired.status if expired else "")

    async def test_read_marks_due_approval_expired_and_filters_atomically(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

            def clock() -> datetime:
                return now

            path = Path(temp_dir) / "approvals.sqlite3"
            context = _context()
            store = ApprovalRequestStore(
                path,
                ttl_seconds=60,
                now_factory=clock,
            )
            request = await store.create(
                context=context,
                tool_call_id="call-expiring-read",
                tool_name="record",
                arguments_sha256="a" * 64,
            )
            now = now + timedelta(seconds=60)

            expired = await store.get(
                request.approval_id,
                user_id=context.user_id,
            )
            pending = await store.list_requests(
                user_id=context.user_id,
                status="pending",
            )
            expired_requests = await store.list_requests(
                user_id=context.user_id,
                status="expired",
            )
            await store.close()
            reopened = ApprovalRequestStore(path, now_factory=clock)
            persisted = await reopened.get(
                request.approval_id,
                user_id=context.user_id,
            )

            self.assertEqual("expired", expired.status if expired else "")
            self.assertEqual([], pending)
            self.assertEqual(
                [request.approval_id],
                [item.approval_id for item in expired_requests],
            )
            self.assertEqual("expired", persisted.status if persisted else "")

    async def test_system_approval_requires_admin_actor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.sqlite3")
            context = _context(access_role="admin", allow_system_tools=True)
            tool = RecordingTool(
                _descriptor(
                    risk=ToolRisk.SYSTEM,
                    permissions=frozenset({ToolPermission.EXECUTE_COMMAND}),
                )
            )
            registry = ToolRegistry(
                [tool],
                policy=ToolPolicy(),
                execution_context=context,
                approval_store=store,
            )
            pending = await registry.execute(
                ToolCall(id="call-1", name="record", arguments="{}")
            )
            assert pending.control is not None

            with self.assertRaisesRegex(ValueError, "admin"):
                await store.approve(
                    str(pending.control.metadata["approval_id"]),
                    actor_user_id=context.user_id,
                    actor_role="operator",
                )


if __name__ == "__main__":
    unittest.main()
