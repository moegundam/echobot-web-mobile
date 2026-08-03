from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from echobot.models import ToolCall
from echobot.tools import BaseTool, ToolRegistry
from echobot.tools.approvals import ApprovalRequestStore, tool_arguments_sha256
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
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.json")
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
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.json")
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

    async def test_approval_store_persists_without_raw_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.json"
            store = ApprovalRequestStore(path)
            tool = RecordingTool(_descriptor(risk=ToolRisk.WRITE))
            registry = ToolRegistry(
                [tool],
                policy=ToolPolicy(),
                execution_context=_context(),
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
            request = await reloaded.get(approval_id)
            raw_file = path.read_text(encoding="utf-8")

            self.assertIsNotNone(request)
            self.assertNotIn("must-not-be-persisted", raw_file)
            self.assertEqual(64, len(request.arguments_sha256 if request else ""))
            json.loads(raw_file)

    async def test_approval_expires_and_stays_expired_after_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

            def clock() -> datetime:
                return now

            path = Path(temp_dir) / "approvals.json"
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
            expired = await reloaded.get(request.approval_id)
            self.assertEqual("expired", expired.status if expired else "")

    async def test_system_approval_requires_admin_actor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = ApprovalRequestStore(Path(temp_dir) / "approvals.json")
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
