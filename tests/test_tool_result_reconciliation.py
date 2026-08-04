from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from echobot.agent import AgentCore
from echobot.models import LLMMessage, ToolCall
from echobot.runtime.agent_traces import AgentTraceStore
from echobot.runtime.session_runner import SessionAgentRunner
from echobot.runtime.sessions import SessionStore
from echobot.tools import ApprovalRequest
from echobot.tools.approvals import tool_arguments_sha256


class FailingProvider:
    async def generate(self, *args, **kwargs):
        raise AssertionError("manual reconciliation must not call the provider")


class ToolFactoryFailure:
    def __call__(self, *args, **kwargs):
        raise AssertionError("manual reconciliation must not create a tool registry")


def make_approval() -> ApprovalRequest:
    return ApprovalRequest(
        approval_id="approval-manual-1",
        user_id="user-1",
        session_name="demo",
        run_id="run-1",
        step_id="1",
        tool_call_id="call-approved",
        tool_name="write_value",
        arguments_sha256=tool_arguments_sha256({"value": "verified"}),
        status="approved",
        created_at="2026-08-03T00:00:00+00:00",
        updated_at="2026-08-03T00:00:00+00:00",
        approved_by="operator-1",
        required_actor_role="operator",
        expires_at="2026-08-03T01:00:00+00:00",
    )


def seed_session(store: SessionStore, approval: ApprovalRequest) -> None:
    session = store.load_or_create_session(approval.session_name)
    session.history = [
        LLMMessage(role="user", content="run the approved action"),
        LLMMessage(
            role="assistant",
            content="",
            tool_calls=[
                ToolCall(
                    id=approval.tool_call_id,
                    name=approval.tool_name,
                    arguments='{"value":"verified"}',
                ),
                ToolCall(
                    id="call-sibling",
                    name="read_after_write",
                    arguments='{"path":"state.txt"}',
                ),
            ],
        ),
        LLMMessage(
            role="tool",
            content=json.dumps(
                {
                    "ok": True,
                    "result": {
                        "status": "approval_required",
                        "approval_id": approval.approval_id,
                        "tool_name": approval.tool_name,
                    },
                },
                ensure_ascii=False,
            ),
            tool_call_id=approval.tool_call_id,
        ),
        LLMMessage(role="assistant", content="waiting for approval"),
    ]
    store.save_session(session)


def make_runner(
    store: SessionStore,
    trace_store: AgentTraceStore | None = None,
) -> SessionAgentRunner:
    return SessionAgentRunner(
        AgentCore(FailingProvider()),
        store,
        tool_registry_factory=ToolFactoryFailure(),
        trace_store=trace_store,
    )


class ToolResultReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconciliation_replaces_history_and_writes_separate_receipts(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            approval = make_approval()
            seed_session(store, approval)
            trace_store = AgentTraceStore(Path(temp_dir) / "traces")
            runner = make_runner(store, trace_store)

            dispatch = await runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content='{"verified":true}',
                trace_run_id="manual-run-1",
            )

            trace_events = trace_store.read_events("demo", "manual-run-1")
            self.assertEqual(
                ["manual_reconciliation", "manual_reconciliation_sibling"],
                [event["source"] for event in trace_events],
            )

            saved = store.load_session(approval.session_name)
            self.assertEqual(
                ["user", "assistant", "tool", "tool"],
                [message.role for message in saved.history],
            )
            self.assertEqual("{\"verified\":true}", saved.history[2].content)
            sibling_payload = json.loads(saved.history[3].content)
            self.assertEqual("call-sibling", saved.history[3].tool_call_id)
            self.assertTrue(sibling_payload["error"])
            self.assertFalse(sibling_payload["ok"])
            self.assertEqual(
                "manual_reconciliation_sibling_result_unavailable",
                sibling_payload["error"]["code"],
            )
            self.assertIn("outcome is unknown", sibling_payload["error"]["message"])
            self.assertEqual("call-sibling", sibling_payload["error"]["tool_call_id"])

            receipt = saved.metadata["approved_tool_dispatches"][approval.approval_id]
            self.assertEqual(
                {
                    "version",
                    "durable_run_id",
                    "scope_sha256",
                    "history_length",
                    "history_sha256",
                    "tool_call_id",
                    "result_sha256",
                    "status",
                    "pending_user_input",
                    "outbound_content_blocks",
                    "receipt_sha256",
                },
                set(receipt),
            )
            marker = saved.metadata["manual_approved_tool_reconciliations"][
                approval.approval_id
            ]
            self.assertEqual(
                {
                    "version",
                    "reconciliation_run_id",
                    "scope_sha256",
                    "approved_tool_receipt_sha256",
                    "result_content_sha256",
                    "marker_sha256",
                },
                set(marker),
            )
            self.assertEqual(receipt["receipt_sha256"], marker["approved_tool_receipt_sha256"])
            self.assertEqual(
                hashlib.sha256(b'{"verified":true}').hexdigest(),
                marker["result_content_sha256"],
            )
            self.assertEqual(approval.tool_call_id, dispatch.tool_call_id)

    async def test_recovery_validates_manual_provenance_after_reload(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            approval = make_approval()
            seed_session(store, approval)
            runner = make_runner(store)
            await runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content="verified result",
            )

            restarted = make_runner(SessionStore(Path(temp_dir) / "sessions"))
            legacy_recovered = await restarted.recover_checkpointed_approved_tool(
                approval.session_name,
                approval=approval,
            )
            self.assertIsNotNone(legacy_recovered)
            recovered = await restarted.recover_manual_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
            )
            self.assertIsNotNone(recovered)
            assert recovered is not None
            self.assertEqual(approval.tool_call_id, recovered.tool_call_id)
            self.assertIsNone(
                await restarted.recover_manual_reconciled_approved_tool(
                    "missing",
                    approval=approval,
                )
            )

    async def test_reconciliation_never_executes_provider_registry_or_siblings(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            approval = make_approval()
            seed_session(store, approval)
            runner = make_runner(store)

            await runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content="externally verified",
            )

    async def test_result_content_must_be_non_empty_and_at_most_16_kib(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            approval = make_approval()
            seed_session(store, approval)
            runner = make_runner(store)

            for invalid in ("", " \n\t", "x" * (16 * 1024 + 1)):
                with self.assertRaises(ValueError):
                    await runner.checkpoint_reconciled_approved_tool(
                        approval.session_name,
                        approval=approval,
                        result_content=invalid,
                    )

            dispatch = await runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content="x" * (16 * 1024),
            )
            self.assertEqual(approval.tool_call_id, dispatch.tool_call_id)

    async def test_tampered_manual_marker_or_legacy_receipt_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            approval = make_approval()
            seed_session(store, approval)
            runner = make_runner(store)
            await runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content="verified result",
            )

            tampered = store.load_session(approval.session_name)
            tampered.metadata["manual_approved_tool_reconciliations"][
                approval.approval_id
            ]["result_content_sha256"] = "0" * 64
            store.save_session(tampered)
            with self.assertRaisesRegex(RuntimeError, "marker is invalid"):
                await runner.recover_manual_reconciled_approved_tool(
                    approval.session_name,
                    approval=approval,
                )

            legacy_store = SessionStore(Path(temp_dir) / "legacy-sessions")
            seed_session(legacy_store, approval)
            legacy_runner = make_runner(legacy_store)
            await legacy_runner.checkpoint_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                result_content="verified result",
            )
            legacy_tampered = legacy_store.load_session(approval.session_name)
            legacy_tampered.metadata["approved_tool_dispatches"][
                approval.approval_id
            ]["result_sha256"] = "0" * 64
            legacy_store.save_session(legacy_tampered)
            with self.assertRaisesRegex(RuntimeError, "receipt is invalid"):
                await legacy_runner.recover_manual_reconciled_approved_tool(
                    approval.session_name,
                    approval=approval,
                )


if __name__ == "__main__":
    unittest.main()
