from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from echobot.agent import AgentCore
from echobot.models import LLMMessage, LLMResponse, ToolCall
from echobot.orchestration.approval_resume import ApprovalResumeService
from echobot.orchestration.durable_runs import DurableRunStore
from echobot.providers.base import LLMProvider
from echobot.runtime.session_runner import SessionAgentRunner
from echobot.runtime.agent_traces import AgentTraceStore
from echobot.runtime.sessions import SessionStore
from echobot.tools import (
    ApprovalRequest,
    ApprovalRequestStore,
    ApprovalValidationError,
    BaseTool,
    ToolDescriptor,
    ToolExecutionContext,
    ToolExecutionOutput,
    ToolPermission,
    ToolPolicy,
    ToolRegistry,
    ToolRisk,
    ToolTraceEvent,
)
from echobot.tools.approvals import tool_arguments_sha256


OWNER_USER_ID = "owner@example.com"
SESSION_NAME = "approval-demo"
JOB_ID = "job-approval-demo"


class RecordingProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0
        self.seen_messages: list[list[LLMMessage]] = []

    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del tools, tool_choice, temperature, max_tokens
        self.calls += 1
        self.seen_messages.append(list(messages))
        return LLMResponse(
            message=LLMMessage(role="assistant", content="continued"),
            model="recording-model",
        )


class RecordingTool(BaseTool):
    description = "Record one test tool execution."
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }

    def __init__(
        self,
        name: str,
        *,
        risk: ToolRisk,
        execution_order: list[str],
    ) -> None:
        self.name = name
        self.tool_descriptor = ToolDescriptor(name=name, risk=risk)
        self.execution_order = execution_order
        self.invocations: list[dict[str, Any]] = []

    async def run(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.invocations.append(dict(arguments))
        self.execution_order.append(self.name)
        return {"tool": self.name, "value": arguments["value"]}


class TraceRecordingTool(RecordingTool):
    async def run(self, arguments: dict[str, Any]) -> ToolExecutionOutput:
        self.invocations.append(dict(arguments))
        self.execution_order.append(self.name)
        return ToolExecutionOutput(
            data={"tool": self.name, "value": arguments["value"]},
            trace_events=[
                ToolTraceEvent("custom_sibling_trace", {"marker": self.name})
            ],
        )


class FailingRecordingTool(RecordingTool):
    async def run(self, arguments: dict[str, Any]):
        self.invocations.append(dict(arguments))
        self.execution_order.append(self.name)
        raise RuntimeError("simulated sibling failure")


class NetworkRecordingTool(RecordingTool):
    def __init__(self, name: str, *, execution_order: list[str]) -> None:
        super().__init__(
            name,
            risk=ToolRisk.EXTERNAL,
            execution_order=execution_order,
        )
        self.tool_descriptor = ToolDescriptor(
            name=name,
            risk=ToolRisk.EXTERNAL,
            permissions=frozenset({ToolPermission.NETWORK_PUBLIC}),
        )


@dataclass(slots=True)
class ResumeHarness:
    service: ApprovalResumeService
    approval: ApprovalRequest
    approval_store: ApprovalRequestStore
    durable_store: DurableRunStore
    provider: RecordingProvider
    session_store: SessionStore

    async def close(self) -> None:
        await self.approval_store.close()
        await self.durable_store.close()


async def build_harness(
    root: Path,
    *,
    tool_calls: list[ToolCall],
    tools: list[RecordingTool],
    approved_arguments: dict[str, Any] | None = None,
    trace_store: AgentTraceStore | None = None,
) -> ResumeHarness:
    approval_store = ApprovalRequestStore(root / "approvals.sqlite3")
    durable_store = DurableRunStore(root / "durable-runs.sqlite3")
    session_store = SessionStore(root / "sessions")
    provider = RecordingProvider()
    runner = SessionAgentRunner(
        AgentCore(provider),
        session_store,
        tool_registry_factory=lambda *_args: ToolRegistry(
            tools,
            policy=ToolPolicy(),
            approval_store=approval_store,
        ),
        trace_store=trace_store,
    )
    service = ApprovalResumeService(
        approval_store=approval_store,
        durable_run_store=durable_store,
        session_runner=runner,
    )

    approved_call = tool_calls[0]
    original_arguments = (
        approved_arguments
        if approved_arguments is not None
        else json.loads(approved_call.arguments)
    )
    context = ToolExecutionContext(
        user_id=OWNER_USER_ID,
        access_role="operator",
        session_name=SESSION_NAME,
        run_id=JOB_ID,
        step_id="1",
    )
    pending = await approval_store.create(
        context=context,
        tool_call_id=approved_call.id,
        tool_name=approved_call.name,
        arguments_sha256=tool_arguments_sha256(original_arguments),
    )
    approval = await approval_store.approve(
        pending.approval_id,
        actor_user_id=OWNER_USER_ID,
        actor_role="operator",
    )

    session = session_store.load_or_create_session(SESSION_NAME)
    session.history = [
        LLMMessage(role="user", content="perform the approved action"),
        LLMMessage(role="assistant", content="", tool_calls=tool_calls),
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
        LLMMessage(
            role="assistant",
            content="Tool execution is waiting for operator approval.",
        ),
    ]
    session_store.save_session(session)
    return ResumeHarness(
        service=service,
        approval=approval,
        approval_store=approval_store,
        durable_store=durable_store,
        provider=provider,
        session_store=session_store,
    )


async def resume(harness: ResumeHarness, **overrides):
    arguments = {
        "owner_user_id": OWNER_USER_ID,
        "actor_role": "operator",
        "session_name": SESSION_NAME,
        "job_id": JOB_ID,
        "route_mode": "force_agent",
    }
    arguments.update(overrides)
    return await harness.service.resume(
        harness.approval.approval_id,
        **arguments,
    )


class ApprovalResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_privacy_mode_blocks_an_approved_network_tool_on_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            execution_order: list[str] = []
            network_tool = NetworkRecordingTool(
                "approved_network",
                execution_order=execution_order,
            )
            harness = await build_harness(
                Path(temp_dir),
                tool_calls=[
                    ToolCall(
                        id="call-network",
                        name=network_tool.name,
                        arguments='{"value":"external"}',
                    )
                ],
                tools=[network_tool],
            )
            try:
                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "unconfirmed",
                ):
                    await resume(harness, privacy_mode=True)

                self.assertEqual([], network_tool.invocations)
                self.assertEqual([], execution_order)
            finally:
                await harness.close()

    async def test_approved_original_call_executes_once_then_continues_without_user_turn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            execution_order: list[str] = []
            approved_tool = RecordingTool(
                "approved_write",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            harness = await build_harness(
                Path(temp_dir),
                tool_calls=[
                    ToolCall(
                        id="call-approved",
                        name=approved_tool.name,
                        arguments='{"value":"original"}',
                    )
                ],
                tools=[approved_tool],
            )
            try:
                outcome = await resume(harness)

                self.assertEqual("completed", outcome.status)
                self.assertEqual([{"value": "original"}], approved_tool.invocations)
                self.assertEqual([approved_tool.name], execution_order)
                self.assertEqual(1, harness.provider.calls)
                provider_messages = harness.provider.seen_messages[0]
                self.assertEqual(
                    ["user", "assistant", "tool"],
                    [message.role for message in provider_messages],
                )
                self.assertEqual(
                    ["perform the approved action"],
                    [
                        message.content
                        for message in provider_messages
                        if message.role == "user"
                    ],
                )
                self.assertEqual(
                    "call-approved",
                    provider_messages[-1].tool_call_id,
                )
            finally:
                await harness.close()

    async def test_sibling_calls_execute_in_order_and_are_not_replayed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            execution_order: list[str] = []
            approved_tool = RecordingTool(
                "approved_write",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            first_sibling = RecordingTool(
                "read_first",
                risk=ToolRisk.READ,
                execution_order=execution_order,
            )
            second_sibling = RecordingTool(
                "read_second",
                risk=ToolRisk.READ,
                execution_order=execution_order,
            )
            harness = await build_harness(
                Path(temp_dir),
                tool_calls=[
                    ToolCall(
                        id="call-approved",
                        name=approved_tool.name,
                        arguments='{"value":"one"}',
                    ),
                    ToolCall(
                        id="call-sibling-1",
                        name=first_sibling.name,
                        arguments='{"value":"two"}',
                    ),
                    ToolCall(
                        id="call-sibling-2",
                        name=second_sibling.name,
                        arguments='{"value":"three"}',
                    ),
                ],
                tools=[approved_tool, first_sibling, second_sibling],
            )
            try:
                first_outcome = await resume(harness)
                second_outcome = await resume(harness)

                self.assertEqual("completed", first_outcome.status)
                self.assertEqual("completed", second_outcome.status)
                self.assertEqual(
                    [approved_tool.name, first_sibling.name, second_sibling.name],
                    execution_order,
                )
                self.assertEqual(1, len(approved_tool.invocations))
                self.assertEqual(1, len(first_sibling.invocations))
                self.assertEqual(1, len(second_sibling.invocations))
                first_provider_messages = harness.provider.seen_messages[0]
                self.assertEqual(
                    ["call-approved", "call-sibling-1", "call-sibling-2"],
                    [
                        message.tool_call_id
                        for message in first_provider_messages
                        if message.role == "tool"
                    ],
                )
            finally:
                await harness.close()

    async def test_sibling_trace_preserves_identity_error_and_custom_event(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            execution_order: list[str] = []
            approved_tool = RecordingTool(
                "approved_write",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            traced_sibling = TraceRecordingTool(
                "traced_sibling",
                risk=ToolRisk.READ,
                execution_order=execution_order,
            )
            failing_sibling = FailingRecordingTool(
                "failing_sibling",
                risk=ToolRisk.READ,
                execution_order=execution_order,
            )
            trace_store = AgentTraceStore(root / "traces")
            harness = await build_harness(
                root,
                tool_calls=[
                    ToolCall(
                        id="call-approved-trace",
                        name=approved_tool.name,
                        arguments='{"value":"one"}',
                    ),
                    ToolCall(
                        id="call-traced-sibling",
                        name=traced_sibling.name,
                        arguments='{"value":"two"}',
                    ),
                    ToolCall(
                        id="call-failing-sibling",
                        name=failing_sibling.name,
                        arguments='{"value":"three"}',
                    ),
                ],
                tools=[approved_tool, traced_sibling, failing_sibling],
                trace_store=trace_store,
            )
            try:
                outcome = await resume(harness, trace_run_id="trace-resume")

                self.assertEqual("completed", outcome.status)
                events = trace_store.read_events(SESSION_NAME, "trace-resume")
                sibling_results = [
                    event
                    for event in events
                    if event.get("event") == "tool_result"
                    and event.get("source") == "approved_resume_sibling"
                ]
                self.assertEqual(
                    ["traced_sibling", "failing_sibling"],
                    [event["tool_name"] for event in sibling_results],
                )
                self.assertEqual(
                    ["call-traced-sibling", "call-failing-sibling"],
                    [event["tool_call_id"] for event in sibling_results],
                )
                self.assertEqual(
                    [False, True],
                    [event["is_error"] for event in sibling_results],
                )
                custom = next(
                    event
                    for event in events
                    if event.get("event") == "custom_sibling_trace"
                )
                self.assertEqual("traced_sibling", custom["tool_name"])
                self.assertEqual("call-traced-sibling", custom["tool_call_id"])
                self.assertEqual("traced_sibling", custom["marker"])
            finally:
                await harness.close()

    async def test_later_sibling_approval_pauses_before_model_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            execution_order: list[str] = []
            approved_tool = RecordingTool(
                "approved_write",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            gated_sibling = RecordingTool(
                "gated_sibling",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            harness = await build_harness(
                Path(temp_dir),
                tool_calls=[
                    ToolCall(
                        id="call-approved",
                        name=approved_tool.name,
                        arguments='{"value":"one"}',
                    ),
                    ToolCall(
                        id="call-needs-approval",
                        name=gated_sibling.name,
                        arguments='{"value":"two"}',
                    ),
                ],
                tools=[approved_tool, gated_sibling],
            )
            try:
                outcome = await resume(harness)

                self.assertEqual("waiting_for_approval", outcome.status)
                self.assertEqual([approved_tool.name], execution_order)
                self.assertEqual([], gated_sibling.invocations)
                self.assertEqual(0, harness.provider.calls)
                pending = await harness.approval_store.list_requests(
                    user_id=OWNER_USER_ID,
                    session_name=SESSION_NAME,
                    status="pending",
                )
                self.assertEqual(1, len(pending))
                self.assertEqual("call-needs-approval", pending[0].tool_call_id)
                self.assertEqual(
                    pending[0].approval_id,
                    outcome.pending_user_input["approval_id"],
                )
            finally:
                await harness.close()

    async def test_digest_and_scope_mismatches_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            scope_order: list[str] = []
            scope_tool = RecordingTool(
                "scope_write",
                risk=ToolRisk.WRITE,
                execution_order=scope_order,
            )
            scope_harness = await build_harness(
                Path(temp_dir) / "scope",
                tool_calls=[
                    ToolCall(
                        id="call-scope",
                        name=scope_tool.name,
                        arguments='{"value":"expected"}',
                    )
                ],
                tools=[scope_tool],
            )
            try:
                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "requested job and session",
                ):
                    await resume(scope_harness, job_id="different-job")
                self.assertEqual([], scope_order)
            finally:
                await scope_harness.close()

            digest_order: list[str] = []
            digest_tool = RecordingTool(
                "digest_write",
                risk=ToolRisk.WRITE,
                execution_order=digest_order,
            )
            digest_harness = await build_harness(
                Path(temp_dir) / "digest",
                tool_calls=[
                    ToolCall(
                        id="call-digest",
                        name=digest_tool.name,
                        arguments='{"value":"tampered"}',
                    )
                ],
                tools=[digest_tool],
                approved_arguments={"value": "expected"},
            )
            try:
                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "not completed",
                ):
                    await resume(digest_harness)
                self.assertEqual([], digest_order)
                self.assertEqual(0, digest_harness.provider.calls)
            finally:
                await digest_harness.close()

    async def test_completed_durable_run_never_reexecutes_approved_tool(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            execution_order: list[str] = []
            approved_tool = RecordingTool(
                "durable_write",
                risk=ToolRisk.WRITE,
                execution_order=execution_order,
            )
            harness = await build_harness(
                Path(temp_dir),
                tool_calls=[
                    ToolCall(
                        id="call-durable",
                        name=approved_tool.name,
                        arguments='{"value":"once"}',
                    )
                ],
                tools=[approved_tool],
            )
            try:
                first_outcome = await resume(harness)
                second_outcome = await resume(harness)

                self.assertEqual("completed", first_outcome.durable_run.status)
                self.assertEqual("completed", second_outcome.durable_run.status)
                self.assertEqual([{"value": "once"}], approved_tool.invocations)
                self.assertEqual([approved_tool.name], execution_order)
                self.assertEqual(1, harness.provider.calls)
                persisted = await harness.durable_store.get(
                    f"approval-{harness.approval.approval_id}",
                    owner_user_id=OWNER_USER_ID,
                )
                self.assertIsNotNone(persisted)
                self.assertEqual(1, persisted.steps[0].attempts)
                self.assertFalse(persisted.steps[0].replayed)
            finally:
                await harness.close()


if __name__ == "__main__":
    unittest.main()
