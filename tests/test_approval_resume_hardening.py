from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from echobot.agent import AgentCore
from echobot.models import LLMMessage, LLMResponse, ToolCall
from echobot.orchestration.approval_resume import ApprovalResumeService
from echobot.orchestration.durable_runs import (
    DurableRunReconciliationRequired,
    DurableRunStore,
)
from echobot.providers.base import LLMProvider
from echobot.runtime.session_runner import SessionAgentRunner
from echobot.runtime.sessions import SessionStore
from echobot.tools import (
    ApprovalRequestStore,
    ApprovalValidationError,
    BaseTool,
    RequestUserInputTool,
    ToolDescriptor,
    ToolExecutionContext,
    ToolExecutionOutput,
    ToolPolicy,
    ToolRegistry,
    ToolRisk,
)
from echobot.tools.approvals import tool_arguments_sha256


OWNER_USER_ID = "owner@example.com"
SESSION_NAME = "restart-demo"
JOB_ID = "job-restart-demo"


class CountingProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del messages, tools, tool_choice, temperature, max_tokens
        self.calls += 1
        return LLMResponse(
            message=LLMMessage(role="assistant", content="continuation-complete"),
            model="counting-model",
        )


class WaitingInputProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del messages, tools, tool_choice, temperature, max_tokens
        self.calls += 1
        tool_calls = [
            ToolCall(
                id="call-follow-up",
                name="request_user_input",
                arguments=json.dumps(
                    {
                        "prompt": "Which file?",
                        "choices": ["a.txt", "b.txt"],
                        "why_needed": "Choose the target.",
                    }
                ),
            )
        ]
        return LLMResponse(
            message=LLMMessage(role="assistant", content="", tool_calls=tool_calls),
            model="waiting-input-model",
            tool_calls=tool_calls,
        )


class WaitingApprovalProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del messages, tools, tool_choice, temperature, max_tokens
        self.calls += 1
        tool_calls = [
            ToolCall(
                id="call-second-approval",
                name=CountingWriteTool.name,
                arguments='{"value":"second"}',
            )
        ]
        return LLMResponse(
            message=LLMMessage(role="assistant", content="", tool_calls=tool_calls),
            model="waiting-approval-model",
            tool_calls=tool_calls,
        )


class CountingWriteTool(BaseTool):
    name = "restart_write"
    description = "Record a write used by restart recovery tests."
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    tool_descriptor = ToolDescriptor(name=name, risk=ToolRisk.WRITE)

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(arguments))
        return {"recorded": dict(arguments)}


class AttachmentCountingWriteTool(CountingWriteTool):
    async def run(self, arguments: dict[str, Any]) -> ToolExecutionOutput:
        self.calls.append(dict(arguments))
        return ToolExecutionOutput(
            data={"recorded": dict(arguments)},
            outbound_content_blocks=[
                {
                    "type": "file_attachment",
                    "file_attachment": {
                        "attachment_id": "file-restart",
                        "name": "restart-proof.txt",
                        "download_url": "/api/attachments/file-restart/content",
                        "workspace_path": "restart-proof.txt",
                        "content_type": "text/plain",
                        "size_bytes": 5,
                    },
                }
            ],
        )


def execution_context(
    user_id: str,
    *,
    session_name: str,
    run_id: str,
) -> ToolExecutionContext:
    return ToolExecutionContext(
        user_id=user_id,
        access_role="operator",
        session_name=session_name,
        run_id=run_id,
        step_id="1",
        route_mode="force_agent",
    )


def build_resume_service(
    *,
    approval_store: ApprovalRequestStore,
    durable_store: DurableRunStore,
    session_store: SessionStore,
    provider: LLMProvider,
    tool: BaseTool,
    extra_tools: list[BaseTool] | None = None,
) -> ApprovalResumeService:
    runner = SessionAgentRunner(
        AgentCore(provider),
        session_store,
        tool_registry_factory=lambda *_args: ToolRegistry(
            [tool, *(extra_tools or [])],
            policy=ToolPolicy(),
            approval_store=approval_store,
        ),
    )
    return ApprovalResumeService(
        approval_store=approval_store,
        durable_run_store=durable_store,
        session_runner=runner,
    )


async def resume_approval(
    service: ApprovalResumeService,
    approval_id: str,
):
    return await service.resume(
        approval_id,
        owner_user_id=OWNER_USER_ID,
        actor_role="operator",
        session_name=SESSION_NAME,
        job_id=JOB_ID,
        route_mode="force_agent",
    )


async def seed_approved_tool_session(
    *,
    approval_store: ApprovalRequestStore,
    session_store: SessionStore,
    tool: BaseTool,
    call_id: str,
    value: str,
):
    context = execution_context(
        OWNER_USER_ID,
        session_name=SESSION_NAME,
        run_id=JOB_ID,
    )
    tool_call = ToolCall(
        id=call_id,
        name=tool.name,
        arguments=json.dumps({"value": value}),
    )
    pending = await approval_store.create(
        context=context,
        tool_call_id=tool_call.id,
        tool_name=tool_call.name,
        arguments_sha256=tool_arguments_sha256({"value": value}),
    )
    approval = await approval_store.approve(
        pending.approval_id,
        actor_user_id=OWNER_USER_ID,
        actor_role="operator",
    )
    session = session_store.load_or_create_session(SESSION_NAME)
    session.history = [
        LLMMessage(role="user", content="perform one durable write"),
        LLMMessage(role="assistant", content="", tool_calls=[tool_call]),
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
                }
            ),
            tool_call_id=approval.tool_call_id,
        ),
        LLMMessage(
            role="assistant",
            content="Tool execution is waiting for operator approval.",
        ),
    ]
    session_store.save_session(session)
    return approval


class ApprovalResumeHardeningTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_scoped_reads_remain_isolated_after_store_reopen(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            first_store = ApprovalRequestStore(path)
            owner_a = execution_context(
                "owner-a@example.com",
                session_name="session-a",
                run_id="run-a",
            )
            owner_b = execution_context(
                "owner-b@example.com",
                session_name="session-b",
                run_id="run-b",
            )
            request_a = await first_store.create(
                context=owner_a,
                tool_call_id="call-a",
                tool_name="write-a",
                arguments_sha256="a" * 64,
            )
            request_b = await first_store.create(
                context=owner_b,
                tool_call_id="call-b",
                tool_name="write-b",
                arguments_sha256="b" * 64,
            )
            await first_store.close()

            reopened_store = ApprovalRequestStore(path)
            try:
                visible_to_a = await reopened_store.list_requests(
                    user_id=owner_a.user_id
                )
                visible_to_b = await reopened_store.list_requests(
                    user_id=owner_b.user_id
                )

                self.assertEqual(
                    [request_a.approval_id],
                    [request.approval_id for request in visible_to_a],
                )
                self.assertEqual(
                    [request_b.approval_id],
                    [request.approval_id for request in visible_to_b],
                )
                self.assertIsNone(
                    await reopened_store.get(
                        request_a.approval_id,
                        user_id=owner_b.user_id,
                    )
                )
                self.assertIsNone(
                    await reopened_store.get(
                        request_b.approval_id,
                        user_id=owner_a.user_id,
                    )
                )
            finally:
                await reopened_store.close()

    async def test_concurrent_approve_and_reject_have_exactly_one_winner(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "approvals.sqlite3"
            approving_store = ApprovalRequestStore(path)
            rejecting_store = ApprovalRequestStore(path)
            context = execution_context(
                OWNER_USER_ID,
                session_name="race-demo",
                run_id="race-job",
            )
            request = await approving_store.create(
                context=context,
                tool_call_id="call-race",
                tool_name="race-write",
                arguments_sha256="c" * 64,
            )

            try:
                results = await asyncio.gather(
                    approving_store.approve(
                        request.approval_id,
                        actor_user_id=context.user_id,
                        actor_role="operator",
                    ),
                    rejecting_store.reject(
                        request.approval_id,
                        actor_user_id=context.user_id,
                        actor_role="operator",
                    ),
                    return_exceptions=True,
                )

                transitions = [
                    result for result in results if not isinstance(result, Exception)
                ]
                failures = [
                    result for result in results if isinstance(result, Exception)
                ]
                self.assertEqual(1, len(transitions))
                self.assertEqual(1, len(failures))
                self.assertIsInstance(failures[0], ApprovalValidationError)
                self.assertIn(transitions[0].status, {"approved", "rejected"})

                persisted = await approving_store.get(
                    request.approval_id,
                    user_id=context.user_id,
                )
                self.assertIsNotNone(persisted)
                self.assertEqual(transitions[0].status, persisted.status)
            finally:
                await approving_store.close()
                await rejecting_store.close()

    async def test_restart_recovers_completed_continuation_without_reexecution(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"

            first_approval_store = ApprovalRequestStore(approval_path)
            first_durable_store = DurableRunStore(durable_path)
            first_session_store = SessionStore(session_path)
            first_provider = CountingProvider()
            first_tool = CountingWriteTool()
            first_service = build_resume_service(
                approval_store=first_approval_store,
                durable_store=first_durable_store,
                session_store=first_session_store,
                provider=first_provider,
                tool=first_tool,
            )
            context = execution_context(
                OWNER_USER_ID,
                session_name=SESSION_NAME,
                run_id=JOB_ID,
            )
            tool_call = ToolCall(
                id="call-restart",
                name=first_tool.name,
                arguments='{"value":"once"}',
            )
            pending = await first_approval_store.create(
                context=context,
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                arguments_sha256=tool_arguments_sha256({"value": "once"}),
            )
            approval = await first_approval_store.approve(
                pending.approval_id,
                actor_user_id=OWNER_USER_ID,
                actor_role="operator",
            )
            session = first_session_store.load_or_create_session(SESSION_NAME)
            session.history = [
                LLMMessage(role="user", content="perform one durable write"),
                LLMMessage(role="assistant", content="", tool_calls=[tool_call]),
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
            first_session_store.save_session(session)

            try:
                first_outcome = await resume_approval(
                    first_service,
                    approval.approval_id,
                )
                self.assertEqual("completed", first_outcome.status)
                self.assertEqual([{"value": "once"}], first_tool.calls)
                self.assertEqual(1, first_provider.calls)

                persisted_session = first_session_store.load_session(SESSION_NAME)
                markers = persisted_session.metadata["approval_continuations"]
                original_marker = json.loads(
                    json.dumps(markers[approval.approval_id])
                )
                markers[approval.approval_id]["response_index"] = 0
                first_session_store.save_session(persisted_session)
                with self.assertRaisesRegex(RuntimeError, "receipt is invalid"):
                    await resume_approval(first_service, approval.approval_id)
                self.assertEqual([{"value": "once"}], first_tool.calls)
                self.assertEqual(1, first_provider.calls)

                persisted_session = first_session_store.load_session(SESSION_NAME)
                persisted_session.metadata["approval_continuations"][
                    approval.approval_id
                ] = original_marker
                first_session_store.save_session(persisted_session)
            finally:
                await first_approval_store.close()
                await first_durable_store.close()

            restarted_approval_store = ApprovalRequestStore(approval_path)
            restarted_durable_store = DurableRunStore(durable_path)
            restarted_session_store = SessionStore(session_path)
            restarted_provider = CountingProvider()
            restarted_tool = CountingWriteTool()
            restarted_service = build_resume_service(
                approval_store=restarted_approval_store,
                durable_store=restarted_durable_store,
                session_store=restarted_session_store,
                provider=restarted_provider,
                tool=restarted_tool,
            )
            try:
                recovered = await resume_approval(
                    restarted_service,
                    approval.approval_id,
                )

                self.assertEqual("completed", recovered.status)
                self.assertIsNotNone(recovered.execution)
                assert recovered.execution is not None
                self.assertEqual(
                    "continuation-complete",
                    recovered.execution.agent_result.response.message.content,
                )
                self.assertEqual("recovered", recovered.execution.agent_result.response.model)
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(0, restarted_provider.calls)
            finally:
                await restarted_approval_store.close()
                await restarted_durable_store.close()

    async def test_crash_after_session_receipt_does_not_resend_model(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"
            approval_store = ApprovalRequestStore(approval_path)
            durable_store = DurableRunStore(durable_path)
            session_store = SessionStore(session_path)
            provider = CountingProvider()
            tool = AttachmentCountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
            )
            context = execution_context(
                OWNER_USER_ID,
                session_name=SESSION_NAME,
                run_id=JOB_ID,
            )
            tool_call = ToolCall(
                id="call-crash",
                name=tool.name,
                arguments='{"value":"once"}',
            )
            pending = await approval_store.create(
                context=context,
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                arguments_sha256=tool_arguments_sha256({"value": "once"}),
            )
            approval = await approval_store.approve(
                pending.approval_id,
                actor_user_id=OWNER_USER_ID,
                actor_role="operator",
            )
            session = session_store.load_or_create_session(SESSION_NAME)
            session.history = [
                LLMMessage(role="user", content="perform one durable write"),
                LLMMessage(role="assistant", content="", tool_calls=[tool_call]),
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
                        }
                    ),
                    tool_call_id=approval.tool_call_id,
                ),
                LLMMessage(
                    role="assistant",
                    content="Tool execution is waiting for operator approval.",
                ),
            ]
            session_store.save_session(session)

            original_mark_completed = durable_store.mark_step_completed
            crashed = False

            async def crash_before_durable_commit(*args, **kwargs):
                nonlocal crashed
                step_id = str(args[1])
                if step_id == "continue-model" and not crashed:
                    crashed = True
                    raise RuntimeError("simulated power loss after session save")
                return await original_mark_completed(*args, **kwargs)

            with patch.object(
                durable_store,
                "mark_step_completed",
                new=crash_before_durable_commit,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated power loss"):
                    await resume_approval(service, approval.approval_id)

            continuation_run = await durable_store.get(
                f"approval-continuation-{approval.approval_id}",
                owner_user_id=OWNER_USER_ID,
            )
            self.assertIsNotNone(continuation_run)
            assert continuation_run is not None
            self.assertEqual("unconfirmed", continuation_run.status)
            self.assertEqual([{"value": "once"}], tool.calls)
            self.assertEqual(1, provider.calls)
            await approval_store.close()
            await durable_store.close()

            recovered_approval_store = ApprovalRequestStore(approval_path)
            recovered_durable_store = DurableRunStore(durable_path)
            recovered_provider = CountingProvider()
            recovered_tool = AttachmentCountingWriteTool()
            recovered_service = build_resume_service(
                approval_store=recovered_approval_store,
                durable_store=recovered_durable_store,
                session_store=SessionStore(session_path),
                provider=recovered_provider,
                tool=recovered_tool,
            )
            try:
                recovered = await resume_approval(
                    recovered_service,
                    approval.approval_id,
                )

                self.assertEqual("completed", recovered.status)
                self.assertEqual([], recovered_tool.calls)
                self.assertEqual(0, recovered_provider.calls)
                self.assertIsNotNone(recovered.execution)
                assert recovered.execution is not None
                self.assertEqual(
                    "restart-proof.txt",
                    recovered.execution.agent_result.outbound_content_blocks[0][
                        "file_attachment"
                    ]["name"],
                )
            finally:
                await recovered_approval_store.close()
                await recovered_durable_store.close()

    async def test_waiting_input_continuation_receipt_recovers_exact_state(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"
            approval_store = ApprovalRequestStore(approval_path)
            durable_store = DurableRunStore(durable_path)
            session_store = SessionStore(session_path)
            provider = WaitingInputProvider()
            tool = CountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
                extra_tools=[RequestUserInputTool()],
            )
            approval = await seed_approved_tool_session(
                approval_store=approval_store,
                session_store=session_store,
                tool=tool,
                call_id="call-waiting-input",
                value="once",
            )
            original_mark_completed = durable_store.mark_step_completed
            crashed = False

            async def crash_after_waiting_receipt(*args, **kwargs):
                nonlocal crashed
                if str(args[1]) == "continue-model" and not crashed:
                    crashed = True
                    raise RuntimeError("simulated crash after waiting receipt")
                return await original_mark_completed(*args, **kwargs)

            with patch.object(
                durable_store,
                "mark_step_completed",
                new=crash_after_waiting_receipt,
            ):
                with self.assertRaisesRegex(RuntimeError, "waiting receipt"):
                    await resume_approval(service, approval.approval_id)

            self.assertEqual(1, provider.calls)
            self.assertEqual([{"value": "once"}], tool.calls)
            receipt = session_store.load_session(SESSION_NAME).metadata[
                "approval_continuations"
            ][approval.approval_id]
            self.assertEqual("waiting_for_input", receipt["status"])
            self.assertEqual("Which file?", receipt["pending_user_input"]["prompt"])
            await approval_store.close()
            await durable_store.close()

            restarted_approval_store = ApprovalRequestStore(approval_path)
            restarted_durable_store = DurableRunStore(durable_path)
            restarted_provider = CountingProvider()
            restarted_tool = CountingWriteTool()
            restarted_service = build_resume_service(
                approval_store=restarted_approval_store,
                durable_store=restarted_durable_store,
                session_store=SessionStore(session_path),
                provider=restarted_provider,
                tool=restarted_tool,
                extra_tools=[RequestUserInputTool()],
            )
            try:
                recovered = await resume_approval(
                    restarted_service,
                    approval.approval_id,
                )

                self.assertEqual("waiting_for_input", recovered.status)
                self.assertIsNotNone(recovered.execution)
                assert recovered.execution is not None
                self.assertEqual(
                    {
                        "prompt": "Which file?",
                        "choices": ["a.txt", "b.txt"],
                        "why_needed": "Choose the target.",
                    },
                    recovered.execution.agent_result.pending_user_input,
                )
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(0, restarted_provider.calls)
            finally:
                await restarted_approval_store.close()
                await restarted_durable_store.close()

    async def test_waiting_approval_continuation_receipt_reconciles_before_next_action(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"
            approval_store = ApprovalRequestStore(approval_path)
            durable_store = DurableRunStore(durable_path)
            session_store = SessionStore(session_path)
            provider = WaitingApprovalProvider()
            tool = CountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
            )
            approval = await seed_approved_tool_session(
                approval_store=approval_store,
                session_store=session_store,
                tool=tool,
                call_id="call-waiting-approval",
                value="first",
            )
            original_mark_completed = durable_store.mark_step_completed
            crashed = False

            async def crash_after_waiting_receipt(*args, **kwargs):
                nonlocal crashed
                if str(args[1]) == "continue-model" and not crashed:
                    crashed = True
                    raise RuntimeError("simulated crash after approval receipt")
                return await original_mark_completed(*args, **kwargs)

            with patch.object(
                durable_store,
                "mark_step_completed",
                new=crash_after_waiting_receipt,
            ):
                with self.assertRaisesRegex(RuntimeError, "approval receipt"):
                    await resume_approval(service, approval.approval_id)

            receipt = session_store.load_session(SESSION_NAME).metadata[
                "approval_continuations"
            ][approval.approval_id]
            self.assertEqual("waiting_for_approval", receipt["status"])
            next_approval_id = receipt["pending_user_input"]["approval_id"]
            self.assertNotEqual(approval.approval_id, next_approval_id)
            continuation_run = await durable_store.get(
                f"approval-continuation-{approval.approval_id}",
                owner_user_id=OWNER_USER_ID,
            )
            self.assertIsNotNone(continuation_run)
            self.assertEqual(
                "unconfirmed",
                continuation_run.status if continuation_run else "",
            )
            await approval_store.close()
            await durable_store.close()

            restarted_approval_store = ApprovalRequestStore(approval_path)
            restarted_durable_store = DurableRunStore(durable_path)
            restarted_provider = CountingProvider()
            restarted_tool = CountingWriteTool()
            restarted_service = build_resume_service(
                approval_store=restarted_approval_store,
                durable_store=restarted_durable_store,
                session_store=SessionStore(session_path),
                provider=restarted_provider,
                tool=restarted_tool,
            )
            try:
                recovered = await resume_approval(
                    restarted_service,
                    approval.approval_id,
                )

                self.assertEqual("waiting_for_approval", recovered.status)
                self.assertEqual(
                    next_approval_id,
                    recovered.pending_user_input["approval_id"],
                )
                reconciled_run = await restarted_durable_store.get(
                    f"approval-continuation-{approval.approval_id}",
                    owner_user_id=OWNER_USER_ID,
                )
                self.assertIsNotNone(reconciled_run)
                self.assertEqual(
                    "completed",
                    reconciled_run.status if reconciled_run else "",
                )
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(0, restarted_provider.calls)
            finally:
                await restarted_approval_store.close()
                await restarted_durable_store.close()

    async def test_crash_after_approved_tool_checkpoint_recovers_without_reexecution(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"
            approval_store = ApprovalRequestStore(approval_path)
            durable_store = DurableRunStore(durable_path)
            session_store = SessionStore(session_path)
            provider = CountingProvider()
            tool = AttachmentCountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
            )
            approval = await seed_approved_tool_session(
                approval_store=approval_store,
                session_store=session_store,
                tool=tool,
                call_id="call-tool-checkpoint",
                value="once",
            )
            original_mark_completed = durable_store.mark_step_completed
            crashed = False

            async def crash_before_tool_durable_commit(*args, **kwargs):
                nonlocal crashed
                step_id = str(args[1])
                if step_id == "execute-approved-tool" and not crashed:
                    crashed = True
                    raise RuntimeError("simulated power loss after tool checkpoint")
                return await original_mark_completed(*args, **kwargs)

            with patch.object(
                durable_store,
                "mark_step_completed",
                new=crash_before_tool_durable_commit,
            ):
                with self.assertRaisesRegex(RuntimeError, "simulated power loss"):
                    await resume_approval(service, approval.approval_id)

            self.assertEqual([{"value": "once"}], tool.calls)
            self.assertEqual(0, provider.calls)
            checkpointed_session = session_store.load_session(SESSION_NAME)
            self.assertIn(
                approval.approval_id,
                checkpointed_session.metadata["approved_tool_dispatches"],
            )
            tool_receipts = checkpointed_session.metadata[
                "approved_tool_dispatches"
            ]
            original_tool_receipt = json.loads(
                json.dumps(tool_receipts[approval.approval_id])
            )
            tool_receipts[approval.approval_id]["result_sha256"] = "0" * 64
            session_store.save_session(checkpointed_session)
            with self.assertRaisesRegex(RuntimeError, "receipt is invalid"):
                await resume_approval(service, approval.approval_id)
            self.assertEqual([{"value": "once"}], tool.calls)
            self.assertEqual(0, provider.calls)
            checkpointed_session = session_store.load_session(SESSION_NAME)
            checkpointed_session.metadata["approved_tool_dispatches"][
                approval.approval_id
            ] = original_tool_receipt
            session_store.save_session(checkpointed_session)
            await approval_store.close()
            await durable_store.close()

            restarted_approval_store = ApprovalRequestStore(approval_path)
            restarted_durable_store = DurableRunStore(durable_path)
            restarted_provider = CountingProvider()
            restarted_tool = AttachmentCountingWriteTool()
            restarted_service = build_resume_service(
                approval_store=restarted_approval_store,
                durable_store=restarted_durable_store,
                session_store=SessionStore(session_path),
                provider=restarted_provider,
                tool=restarted_tool,
            )
            try:
                recovered = await resume_approval(
                    restarted_service,
                    approval.approval_id,
                )

                self.assertEqual("completed", recovered.status)
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(1, restarted_provider.calls)
                self.assertIsNotNone(recovered.execution)
                assert recovered.execution is not None
                blocks = recovered.execution.agent_result.outbound_content_blocks
                self.assertEqual(1, len(blocks))
                self.assertEqual(
                    "restart-proof.txt",
                    blocks[0]["file_attachment"]["name"],
                )
            finally:
                await restarted_approval_store.close()
                await restarted_durable_store.close()

    async def test_tool_result_without_local_receipt_requires_manual_reconciliation(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_store = ApprovalRequestStore(root / "approvals.sqlite3")
            durable_store = DurableRunStore(root / "durable-runs.sqlite3")
            session_store = SessionStore(root / "sessions")
            provider = CountingProvider()
            tool = CountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
            )
            approval = await seed_approved_tool_session(
                approval_store=approval_store,
                session_store=session_store,
                tool=tool,
                call_id="call-missing-tool-receipt",
                value="once",
            )
            original_save_session = session_store.save_session

            def fail_tool_receipt(session):
                markers = session.metadata.get("approved_tool_dispatches")
                if isinstance(markers, dict) and approval.approval_id in markers:
                    raise OSError("simulated loss before approved-tool receipt")
                return original_save_session(session)

            try:
                with patch.object(
                    session_store,
                    "save_session",
                    side_effect=fail_tool_receipt,
                ):
                    with self.assertRaisesRegex(
                        ApprovalValidationError,
                        "unconfirmed",
                    ):
                        await resume_approval(service, approval.approval_id)

                self.assertEqual([{"value": "once"}], tool.calls)
                self.assertEqual(0, provider.calls)
                persisted_session = session_store.load_session(SESSION_NAME)
                self.assertNotIn(
                    "approved_tool_dispatches",
                    persisted_session.metadata,
                )
                current_approval = await approval_store.get(
                    approval.approval_id,
                    user_id=OWNER_USER_ID,
                )
                self.assertIsNotNone(current_approval)
                self.assertEqual(
                    "consumed",
                    current_approval.status if current_approval else "",
                )
                tool_run = await durable_store.get(
                    f"approval-{approval.approval_id}",
                    owner_user_id=OWNER_USER_ID,
                )
                self.assertIsNotNone(tool_run)
                self.assertEqual("unconfirmed", tool_run.status if tool_run else "")

                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "acknowledgement",
                ):
                    await service.reconcile_unreceipted_tool_result(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_tool_result_is_verified=False,
                        result_content='{"recorded":"once"}',
                    )

                reconciled = await service.reconcile_unreceipted_tool_result(
                    approval.approval_id,
                    owner_user_id=OWNER_USER_ID,
                    actor_role="operator",
                    session_name=SESSION_NAME,
                    job_id=JOB_ID,
                    acknowledge_tool_result_is_verified=True,
                    result_content='{"recorded":"once"}',
                )
                self.assertEqual("result_confirmed", reconciled.status)
                self.assertIn("does not execute", reconciled.warning)
                self.assertEqual("pending", reconciled.durable_run.status)
                self.assertTrue(reconciled.durable_run.steps[0].reconciled)
                self.assertEqual(
                    "completed",
                    reconciled.durable_run.steps[0].status,
                )
                self.assertEqual([{"value": "once"}], tool.calls)
                self.assertEqual(0, provider.calls)

                repeated = await service.reconcile_unreceipted_tool_result(
                    approval.approval_id,
                    owner_user_id=OWNER_USER_ID,
                    actor_role="operator",
                    session_name=SESSION_NAME,
                    job_id=JOB_ID,
                    acknowledge_tool_result_is_verified=True,
                    result_content='{"recorded":"once"}',
                )
                self.assertEqual(
                    reconciled.durable_run.revision,
                    repeated.durable_run.revision,
                )
                with self.assertRaisesRegex(RuntimeError, "differs"):
                    await service.reconcile_unreceipted_tool_result(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_tool_result_is_verified=True,
                        result_content='{"recorded":"different"}',
                    )

                resumed = await resume_approval(service, approval.approval_id)
                self.assertEqual("completed", resumed.status)
                self.assertEqual([{"value": "once"}], tool.calls)
                self.assertEqual(1, provider.calls)

                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "continuation",
                ):
                    await service.reconcile_unreceipted_tool_result(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_tool_result_is_verified=True,
                        result_content='{"recorded":"once"}',
                    )
            finally:
                await approval_store.close()
                await durable_store.close()

    async def test_provider_response_without_local_receipt_stays_fail_closed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            approval_path = root / "approvals.sqlite3"
            durable_path = root / "durable-runs.sqlite3"
            session_path = root / "sessions"
            approval_store = ApprovalRequestStore(approval_path)
            durable_store = DurableRunStore(durable_path)
            session_store = SessionStore(session_path)
            provider = CountingProvider()
            tool = CountingWriteTool()
            service = build_resume_service(
                approval_store=approval_store,
                durable_store=durable_store,
                session_store=session_store,
                provider=provider,
                tool=tool,
            )
            approval = await seed_approved_tool_session(
                approval_store=approval_store,
                session_store=session_store,
                tool=tool,
                call_id="call-missing-model-receipt",
                value="once",
            )
            original_save_session = session_store.save_session

            def fail_continuation_receipt(session):
                if "approval_continuations" in session.metadata:
                    raise OSError("simulated loss before continuation receipt")
                return original_save_session(session)

            with patch.object(
                session_store,
                "save_session",
                side_effect=fail_continuation_receipt,
            ):
                with self.assertRaisesRegex(RuntimeError, "unconfirmed"):
                    await resume_approval(service, approval.approval_id)

            self.assertEqual([{"value": "once"}], tool.calls)
            self.assertEqual(1, provider.calls)
            persisted_session = session_store.load_session(SESSION_NAME)
            self.assertNotIn("approval_continuations", persisted_session.metadata)
            continuation_run = await durable_store.get(
                f"approval-continuation-{approval.approval_id}",
                owner_user_id=OWNER_USER_ID,
            )
            self.assertIsNotNone(continuation_run)
            assert continuation_run is not None
            self.assertEqual("unconfirmed", continuation_run.status)
            await approval_store.close()
            await durable_store.close()

            restarted_approval_store = ApprovalRequestStore(approval_path)
            restarted_durable_store = DurableRunStore(durable_path)
            restarted_provider = CountingProvider()
            restarted_tool = CountingWriteTool()
            restarted_service = build_resume_service(
                approval_store=restarted_approval_store,
                durable_store=restarted_durable_store,
                session_store=SessionStore(session_path),
                provider=restarted_provider,
                tool=restarted_tool,
            )
            try:
                with self.assertRaisesRegex(
                    DurableRunReconciliationRequired,
                    "unconfirmed",
                ):
                    await resume_approval(
                        restarted_service,
                        approval.approval_id,
                    )
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(0, restarted_provider.calls)

                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "acknowledg",
                ):
                    await restarted_service.authorize_unreceipted_continuation_retry(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_unreceipted_continuation=False,
                    )

                reconciliation = (
                    await restarted_service.authorize_unreceipted_continuation_retry(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_unreceipted_continuation=True,
                    )
                )
                self.assertEqual("ready_for_retry", reconciliation.status)
                self.assertIn("may already", reconciliation.warning)
                self.assertTrue(reconciliation.durable_run.steps[0].reconciled)
                self.assertEqual(
                    "pending",
                    reconciliation.durable_run.steps[0].status,
                )

                repeated = (
                    await restarted_service.authorize_unreceipted_continuation_retry(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_unreceipted_continuation=True,
                    )
                )
                self.assertEqual(
                    reconciliation.durable_run.revision,
                    repeated.durable_run.revision,
                )

                recovered = await resume_approval(
                    restarted_service,
                    approval.approval_id,
                )
                self.assertEqual("completed", recovered.status)
                self.assertEqual([], restarted_tool.calls)
                self.assertEqual(1, restarted_provider.calls)

                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "checkpoint exists|unconfirmed",
                ):
                    await restarted_service.authorize_unreceipted_continuation_retry(
                        approval.approval_id,
                        owner_user_id=OWNER_USER_ID,
                        actor_role="operator",
                        session_name=SESSION_NAME,
                        job_id=JOB_ID,
                        acknowledge_unreceipted_continuation=True,
                    )
            finally:
                await restarted_approval_store.close()
                await restarted_durable_store.close()


if __name__ == "__main__":
    unittest.main()
