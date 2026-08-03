from __future__ import annotations

import asyncio
import gc
import json
import tempfile
import unittest
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from echobot import AgentCore, LLMMessage, LLMResponse
from echobot.app.services.chat import ChatService
from echobot.atomic_files import AtomicWriteCommitUncertainError
from echobot.orchestration import (
    ApprovalResumeService,
    ConversationCoordinator,
    ConversationJobStore,
    DecisionEngine,
    DurableRunStore,
    RoleCardRegistry,
    RoleplayEngine,
    SessionTurnConflictError,
)
from echobot.models import ToolCall
from echobot.orchestration.jobs import JOB_CANCELLED_TEXT
from echobot.providers.base import LLMProvider
from echobot.runtime.session_runner import SessionAgentRunner
from echobot.runtime.sessions import SessionStore
from echobot.tools import (
    ApprovalValidationError,
    ApprovalRequestStore,
    BaseTool,
    RequestUserInputTool,
    ToolDescriptor,
    ToolExecutionContext,
    ToolPermission,
    ToolPolicy,
    ToolRegistry,
    ToolRisk,
)
from echobot.tools.approvals import tool_arguments_sha256


class FakeRoleplayProvider(LLMProvider):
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
        system_text = "\n".join(
            message.content_text
            for message in messages
            if getattr(message, "role", "") == "system"
        )
        user_text = messages[-1].content_text if messages else ""
        if "The system decided this request needs the full agent" in system_text:
            content = "working"
        elif user_text.startswith("The full agent needs one follow-up answer before continuing."):
            content = "让我先确认一下。"
        elif user_text.startswith("The full agent finished the task."):
            content = "done"
        elif user_text.startswith("The full agent failed while handling the task."):
            content = "failed"
        else:
            content = "pong"
        return LLMResponse(
            message=LLMMessage(role="assistant", content=content),
            model="fake-roleplay-model",
        )

    async def stream_generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ):
        response = await self.generate(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        yield response.message.content


class SlowAgentProvider(LLMProvider):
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
        await asyncio.sleep(5)
        return LLMResponse(
            message=LLMMessage(role="assistant", content="done-late"),
            model="slow-agent-model",
        )


class CapturingAgentProvider(LLMProvider):
    def __init__(self) -> None:
        self.messages = []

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
        self.messages = list(messages)
        return LLMResponse(
            message=LLMMessage(role="assistant", content="done"),
            model="capturing-agent-model",
        )


class AskUserInputProvider(LLMProvider):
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
        tool_calls = [
            ToolCall(
                id="call_need_input",
                name="request_user_input",
                arguments='{"prompt":"请确认要修改哪个文件。"}',
            )
        ]
        return LLMResponse(
            message=LLMMessage(
                role="assistant",
                content="",
                tool_calls=tool_calls,
            ),
            model="ask-input-model",
            tool_calls=tool_calls,
        )


class AskThenContinueProvider(LLMProvider):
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
        if self.calls == 1:
            tool_calls = [
                ToolCall(
                    id="call_need_input",
                    name="request_user_input",
                    arguments='{"prompt":"请确认要修改哪个文件。"}',
                )
            ]
            return LLMResponse(
                message=LLMMessage(
                    role="assistant",
                    content="",
                    tool_calls=tool_calls,
                ),
                model="ask-input-model",
                tool_calls=tool_calls,
            )

        return LLMResponse(
            message=LLMMessage(role="assistant", content="done-after-input"),
            model="continue-model",
        )


class ApprovalToolProvider(LLMProvider):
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
        tool_calls = [
            ToolCall(
                id="call_write",
                name="write_fixture",
                arguments='{"value":"updated"}',
            )
        ]
        return LLMResponse(
            message=LLMMessage(role="assistant", content="", tool_calls=tool_calls),
            model="approval-tool-model",
            tool_calls=tool_calls,
        )


class OneWriteThenDoneProvider(LLMProvider):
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
        if self.calls == 1:
            tool_calls = [
                ToolCall(
                    id="call_write_default_role",
                    name="write_fixture",
                    arguments='{"value":"must-not-run"}',
                )
            ]
            return LLMResponse(
                message=LLMMessage(
                    role="assistant",
                    content="",
                    tool_calls=tool_calls,
                ),
                model="default-role-model",
                tool_calls=tool_calls,
            )
        return LLMResponse(
            message=LLMMessage(role="assistant", content="done"),
            model="default-role-model",
        )


class WriteFixtureTool(BaseTool):
    name = "write_fixture"
    description = "Write a test fixture."
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    tool_descriptor = ToolDescriptor(
        name=name,
        risk=ToolRisk.WRITE,
        permissions=frozenset({ToolPermission.WRITE_WORKSPACE}),
        source="test",
    )

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def run(self, arguments):
        self.calls.append(dict(arguments))
        return {"value": str(arguments.get("value", ""))}


class ConversationCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_service_default_actor_role_cannot_execute_write_tool(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            provider = OneWriteThenDoneProvider()
            tool = WriteFixtureTool()
            coordinator, _session_store = self._build_coordinator(
                workspace,
                agent_provider=provider,
                tool_registry_factory=lambda *_args: ToolRegistry(
                    [tool],
                    policy=ToolPolicy(),
                ),
            )
            try:
                started = await ChatService(coordinator).run_prompt(
                    "demo",
                    "write a file",
                    route_mode="force_agent",
                )
                self.assertIsNotNone(started.job_id)
                assert started.job_id is not None
                settled = await self._wait_for_job_to_settle(
                    coordinator,
                    started.job_id,
                )

                self.assertEqual("user", settled.actor_role)
                self.assertEqual([], tool.calls)
                self.assertEqual("completed", settled.status)
            finally:
                await coordinator.close()

    async def test_delegated_ack_can_be_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                agent_provider=FakeRoleplayProvider(),
                delegated_ack_enabled=False,
            )

            result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
            )

            job = await self._wait_for_job_to_settle(
                coordinator,
                result.job_id or "",
            )

            session = session_store.load_session("demo")
            await coordinator.close()

            assert job is not None
            self.assertTrue(result.delegated)
            self.assertFalse(result.completed)
            self.assertEqual("", result.response_text)
            self.assertEqual("", job.immediate_response)
            self.assertEqual("completed", job.status)
            self.assertEqual(
                ["Please set a cron reminder", "done"],
                [message.content for message in session.history],
            )

    async def test_job_create_failure_does_not_persist_orphaned_user_turn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                delegated_ack_enabled=False,
            )
            session_store.load_or_create_session("demo")
            try:
                with patch.object(
                    coordinator._jobs,
                    "create",
                    side_effect=OSError("simulated job persistence failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError,
                        "job persistence failure",
                    ):
                        await coordinator.handle_user_turn(
                            "demo",
                            "Please set a cron reminder",
                            route_mode="force_agent",
                            actor_user_id="operator@example.test",
                            actor_role="operator",
                        )

                persisted = session_store.load_session("demo")
                self.assertEqual([], persisted.history)
                self.assertEqual([], await coordinator.list_jobs(limit=10))
            finally:
                await coordinator.close()

    async def test_session_save_failure_marks_job_failed_without_visible_turn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                delegated_ack_enabled=False,
            )
            session_store.load_or_create_session("demo")
            try:
                with patch.object(
                    session_store,
                    "save_session",
                    side_effect=OSError("simulated session persistence failure"),
                ):
                    with self.assertRaisesRegex(
                        OSError,
                        "session persistence failure",
                    ):
                        await coordinator.handle_user_turn(
                            "demo",
                            "Please set a cron reminder",
                            route_mode="force_agent",
                            actor_user_id="operator@example.test",
                            actor_role="operator",
                        )

                jobs = await coordinator.list_jobs(limit=10)
                self.assertEqual(1, len(jobs))
                self.assertEqual("failed", jobs[0].status)
                self.assertIn("session persistence failure", jobs[0].error)
                persisted = session_store.load_session("demo")
                self.assertEqual([], persisted.history)
            finally:
                await coordinator.close()

    async def test_job_create_commit_uncertain_marks_candidate_failed_without_turn(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            job_path = workspace / "jobs.json"
            agent_provider = CapturingAgentProvider()
            coordinator, session_store = self._build_coordinator(
                workspace,
                agent_provider=agent_provider,
                delegated_ack_enabled=False,
                job_store_path=job_path,
            )
            session_store.load_or_create_session("demo")
            try:
                original_save_payload = coordinator._jobs._save_payload
                save_calls = 0

                def save_job_then_report_uncertain(
                    payload: dict[str, object],
                ) -> None:
                    nonlocal save_calls
                    original_save_payload(payload)
                    save_calls += 1
                    if save_calls == 1:
                        raise AtomicWriteCommitUncertainError(
                            job_path,
                            OSError("simulated post-replace job fsync failure"),
                        )

                with patch.object(
                    coordinator._jobs,
                    "_save_payload",
                    side_effect=save_job_then_report_uncertain,
                ):
                    with patch.object(
                        coordinator,
                        "_start_background_job",
                    ) as start_background:
                        with self.assertRaises(AtomicWriteCommitUncertainError):
                            await coordinator.handle_user_turn(
                                "demo",
                                "Please set a cron reminder",
                                route_mode="force_agent",
                                actor_user_id="operator@example.test",
                                actor_role="operator",
                            )

                        start_background.assert_not_called()

                jobs = await coordinator.list_jobs(session_name="demo", limit=10)
                self.assertEqual(1, len(jobs))
                self.assertEqual("failed", jobs[0].status)
                self.assertIn("work was not started", jobs[0].error)
                persisted_job = await ConversationJobStore(job_path).get(
                    jobs[0].job_id,
                )
                self.assertIsNotNone(persisted_job)
                self.assertEqual(
                    "failed",
                    persisted_job.status if persisted_job else "",
                )
                self.assertEqual(
                    [],
                    session_store.load_session("demo").history,
                )
                self.assertEqual([], agent_provider.messages)
            finally:
                await coordinator.close()

    async def test_session_save_commit_uncertain_marks_job_failed_without_starting_agent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            agent_provider = CapturingAgentProvider()
            coordinator, session_store = self._build_coordinator(
                workspace,
                agent_provider=agent_provider,
                delegated_ack_enabled=False,
                job_store_path=workspace / "jobs.json",
            )
            session_store.load_or_create_session("demo")
            original_save_session = session_store.save_session
            session_path = session_store._session_path("demo")

            def save_session_then_report_uncertain(session) -> None:
                original_save_session(session)
                raise AtomicWriteCommitUncertainError(
                    session_path,
                    OSError("simulated post-replace session fsync failure"),
                )

            try:
                with patch.object(
                    session_store,
                    "save_session",
                    side_effect=save_session_then_report_uncertain,
                ):
                    with patch.object(
                        coordinator,
                        "_start_background_job",
                    ) as start_background:
                        with self.assertRaises(AtomicWriteCommitUncertainError):
                            await coordinator.handle_user_turn(
                                "demo",
                                "Please set a cron reminder",
                                route_mode="force_agent",
                                actor_user_id="operator@example.test",
                                actor_role="operator",
                            )

                        start_background.assert_not_called()

                jobs = await coordinator.list_jobs(session_name="demo", limit=10)
                self.assertEqual(1, len(jobs))
                self.assertEqual("failed", jobs[0].status)
                self.assertIn("post-replace session fsync failure", jobs[0].error)
                persisted_session = session_store.load_session("demo")
                self.assertEqual(1, len(persisted_session.history))
                self.assertEqual(
                    "Please set a cron reminder",
                    persisted_session.history[0].content,
                )
                self.assertEqual([], agent_provider.messages)
            finally:
                await coordinator.close()

    async def test_response_language_reaches_agent_without_persisting_instruction(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            agent_provider = CapturingAgentProvider()
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                agent_provider=agent_provider,
                delegated_ack_enabled=False,
            )

            result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
                response_language="zh-Hant",
            )

            job = await self._wait_for_job_to_settle(
                coordinator,
                result.job_id or "",
            )

            session = session_store.load_session("demo")
            await coordinator.close()

            assert job is not None
            self.assertEqual("zh-Hant", job.response_language)
            system_text = "\n".join(
                message.content_text
                for message in agent_provider.messages
                if getattr(message, "role", "") == "system"
            )
            self.assertIn("Default response language: Traditional Chinese", system_text)
            self.assertIn("If the user's latest prompt explicitly requests another response language", system_text)
            history_text = "\n".join(str(message.content) for message in session.history)
            self.assertNotIn("Default response language", history_text)

    async def test_close_cancels_pending_job_without_runtime_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(Path(temp_dir))

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                result = await coordinator.handle_user_turn(
                    "demo",
                    "Please set a cron reminder",
                )
                await coordinator.close()
                job = await coordinator.get_job(result.job_id or "")

                self.assertIsNotNone(job)
                assert job is not None
                self.assertEqual("cancelled", job.status)
                self.assertEqual(JOB_CANCELLED_TEXT, job.final_response)

                session = session_store.load_session("demo")
                self.assertEqual(
                    ["Please set a cron reminder", "working"],
                    [message.content for message in session.history],
                )

                coordinator = None
                gc.collect()

            self.assertEqual([], self._never_awaited_warnings(caught))

    async def test_cancel_job_before_runner_starts_does_not_leave_warning(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(Path(temp_dir))

            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                result = await coordinator.handle_user_turn(
                    "demo",
                    "Please set a cron reminder",
                )
                job = await coordinator.cancel_job(result.job_id or "")

                self.assertIsNotNone(job)
                assert job is not None
                self.assertEqual("cancelled", job.status)
                self.assertEqual(JOB_CANCELLED_TEXT, job.final_response)

                session = session_store.load_session("demo")
                self.assertEqual(
                    [
                        "Please set a cron reminder",
                        "working",
                        JOB_CANCELLED_TEXT,
                    ],
                    [message.content for message in session.history],
                )

                await coordinator.close()
                coordinator = None
                gc.collect()

            self.assertEqual([], self._never_awaited_warnings(caught))

    async def test_background_job_can_pause_for_user_input(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                agent_provider=AskUserInputProvider(),
                tool_registry_factory=lambda *_args: ToolRegistry([RequestUserInputTool()]),
            )

            result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
            )

            job = await self._wait_for_job_to_settle(
                coordinator,
                result.job_id or "",
            )

            session = session_store.load_session("demo")
            await coordinator.close()

            assert job is not None
            self.assertEqual("waiting_for_input", job.status)
            self.assertEqual(
                "请确认要修改哪个文件。",
                job.pending_user_input["prompt"],
            )
            self.assertIn("让我先确认一下。", job.final_response)
            self.assertIn("请确认要修改哪个文件。", job.final_response)
            self.assertIn("让我先确认一下。", session.history[-1].content_text)
            self.assertIn("请确认要修改哪个文件。", session.history[-1].content_text)
            self.assertEqual(
                job.job_id,
                session.metadata["pending_user_input"]["job_id"],
            )

    async def test_reply_to_pending_user_input_forces_agent_continuation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, session_store = self._build_coordinator(
                Path(temp_dir),
                agent_provider=AskThenContinueProvider(),
                tool_registry_factory=lambda *_args: ToolRegistry([RequestUserInputTool()]),
            )

            first_result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
            )
            await self._wait_for_job_to_settle(
                coordinator,
                first_result.job_id or "",
            )

            second_result = await coordinator.handle_user_turn(
                "demo",
                "src/app.py",
            )

            second_job = await self._wait_for_job_to_settle(
                coordinator,
                second_result.job_id or "",
            )

            session = session_store.load_session("demo")
            await coordinator.close()

            assert second_job is not None
            self.assertTrue(second_result.delegated)
            self.assertEqual("completed", second_job.status)
            self.assertEqual("done", second_job.final_response)
            self.assertNotIn("pending_user_input", session.metadata)

    async def test_background_job_can_pause_for_tool_approval(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            approvals = ApprovalRequestStore(workspace / "approvals.json")
            coordinator, _session_store = self._build_coordinator(
                workspace,
                agent_provider=ApprovalToolProvider(),
                tool_registry_factory=lambda session_name, _scheduled: ToolRegistry(
                    [WriteFixtureTool()],
                    policy=ToolPolicy(),
                    execution_context=ToolExecutionContext(
                        user_id="test-user",
                        access_role="operator",
                        session_name=session_name,
                        run_id="test-run",
                    ),
                    approval_store=approvals,
                ),
            )

            result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
                actor_user_id="test-user",
                actor_role="operator",
            )
            job = await self._wait_for_job_to_settle(
                coordinator,
                result.job_id or "",
            )
            counts = await coordinator.job_counts()
            await coordinator.close()

            assert job is not None
            self.assertEqual("waiting_for_approval", job.status)
            self.assertIsNone(job.pending_user_input)
            self.assertIsNotNone(job.pending_approval)
            assert job.pending_approval is not None
            self.assertEqual("write_fixture", job.pending_approval["tool_name"])
            self.assertTrue(str(job.pending_approval["approval_id"]))
            self.assertEqual("", job.finished_at)
            self.assertEqual(1, counts["waiting_for_approval"])
            self.assertNotEqual("completed", job.status)

    async def test_job_store_restores_running_job_as_failed_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="demo",
                prompt="Please set a cron reminder",
                immediate_response="working",
                role_name="default",
            )

            reloaded_store = ConversationJobStore(store_path)
            restored = await reloaded_store.get(created.job_id)

            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual("failed", restored.status)
            self.assertEqual("任务因 EchoBot 重启而中断。", restored.final_response)
            self.assertEqual("任务因 EchoBot 重启而中断。", restored.error)

    async def test_job_store_preserves_waiting_for_approval_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="demo",
                prompt="Please update the fixture",
                immediate_response="working",
                role_name="default",
            )
            waiting = await store.set_waiting_for_approval(
                created.job_id,
                final_response="Tool execution is waiting for operator approval.",
                steps=1,
                pending_approval={
                    "approval_id": "approval-1",
                    "tool_name": "write_fixture",
                    "api_key": "must-not-be-persisted",
                },
            )

            reloaded_store = ConversationJobStore(store_path)
            restored = await reloaded_store.get(created.job_id)
            counts = await reloaded_store.counts()

            self.assertIsNotNone(waiting)
            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual("waiting_for_approval", restored.status)
            self.assertIsNone(restored.pending_user_input)
            self.assertEqual(
                {
                    "approval_id": "approval-1",
                    "tool_name": "write_fixture",
                },
                restored.pending_approval,
            )
            self.assertEqual("", restored.finished_at)
            self.assertEqual(1, counts["waiting_for_approval"])

    async def test_job_store_persists_actor_identity_and_role(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="demo",
                prompt="Run an operator task",
                immediate_response="working",
                role_name="default",
                actor_user_id="owner-scope",
                actor_role="Operator",
            )

            restored = await ConversationJobStore(store_path).get(created.job_id)

            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual("owner-scope", restored.actor_user_id)
            self.assertEqual("operator", restored.actor_role)

    async def test_job_store_defaults_omitted_actor_role_to_user(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            created = await ConversationJobStore(store_path).create(
                session_name="demo",
                prompt="Run a regular user task",
                immediate_response="working",
                role_name="default",
            )

            restored = await ConversationJobStore(store_path).get(created.job_id)

            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual("user", created.actor_role)
            self.assertEqual("user", restored.actor_role)

    async def test_job_store_downgrades_invalid_persisted_actor_role(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            created = await store.create(
                session_name="demo",
                prompt="Run an operator task",
                immediate_response="working",
                role_name="default",
                actor_user_id="owner-scope",
                actor_role="operator",
            )
            payload = json.loads(store_path.read_text(encoding="utf-8"))
            payload["jobs"][0]["actor_role"] = "super-admin"
            store_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )

            restored = await ConversationJobStore(store_path).get(created.job_id)

            self.assertIsNotNone(restored)
            assert restored is not None
            self.assertEqual("user", restored.actor_role)

    async def test_job_store_persists_concurrent_creates_without_losing_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)

            await asyncio.gather(
                store.create(
                    session_name="alpha",
                    prompt="first",
                    immediate_response="",
                    role_name="default",
                ),
                store.create(
                    session_name="beta",
                    prompt="second",
                    immediate_response="",
                    role_name="default",
                ),
                store.create(
                    session_name="gamma",
                    prompt="third",
                    immediate_response="",
                    role_name="default",
                ),
            )

            reloaded_store = ConversationJobStore(store_path)
            jobs = await reloaded_store.list_jobs(limit=10)

            self.assertEqual(3, len(jobs))
            self.assertEqual(
                {"alpha", "beta", "gamma"},
                {job.session_name for job in jobs},
            )

    async def test_job_store_atomic_write_preserves_previous_file_on_replace_failure(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store_path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(store_path)
            first = await store.create(
                session_name="alpha",
                prompt="first",
                immediate_response="",
                role_name="default",
            )

            with patch(
                "echobot.atomic_files.os.replace",
                side_effect=OSError("simulated replace failure"),
            ):
                with self.assertRaisesRegex(OSError, "replace failure"):
                    await store.create(
                        session_name="beta",
                        prompt="second",
                        immediate_response="",
                        role_name="default",
                    )

            restored = ConversationJobStore(store_path)
            jobs = await restored.list_jobs(limit=10)
            self.assertEqual([first.job_id], [job.job_id for job in jobs])
            self.assertEqual([], list(store_path.parent.glob(".*.tmp")))
            self.assertEqual(0o600, store_path.stat().st_mode & 0o777)

    async def test_session_alias_cannot_bypass_running_agent_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            coordinator, _session_store = self._build_coordinator(Path(temp_dir))
            first = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
            )

            with self.assertRaisesRegex(
                SessionTurnConflictError,
                "active agent job",
            ):
                await coordinator.handle_user_turn(
                    " Demo ",
                    "start another task",
                )

            jobs = await coordinator.list_jobs(session_name="demo", limit=10)
            self.assertEqual([first.job_id], [job.job_id for job in jobs])
            await coordinator.close()

    async def test_expired_approval_cancels_job_and_allows_next_turn(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            now = datetime(2026, 8, 3, 0, 0, tzinfo=UTC)

            def clock() -> datetime:
                return now

            owner_user_id = "owner-scope"
            approval_store = ApprovalRequestStore(
                workspace / "approvals.sqlite3",
                ttl_seconds=60,
                now_factory=clock,
            )
            durable_store = DurableRunStore(workspace / "runs.sqlite3")
            job_store = ConversationJobStore(workspace / "jobs.json")
            session_store = SessionStore(workspace / "sessions")
            agent_session_store = SessionStore(workspace / "agent_sessions")
            role_registry = RoleCardRegistry.discover(project_root=workspace)
            runner = SessionAgentRunner(
                AgentCore(FakeRoleplayProvider()),
                agent_session_store,
            )
            coordinator = ConversationCoordinator(
                session_store=session_store,
                agent_runner=runner,
                decision_engine=DecisionEngine(),
                roleplay_engine=RoleplayEngine(
                    AgentCore(FakeRoleplayProvider()),
                    role_registry,
                ),
                role_registry=role_registry,
                job_store=job_store,
                approval_resume_service=ApprovalResumeService(
                    approval_store=approval_store,
                    durable_run_store=durable_store,
                    session_runner=runner,
                ),
            )
            job = await job_store.create(
                session_name="demo",
                prompt="write a file",
                immediate_response="working",
                role_name="default",
                route_mode="force_agent",
                actor_user_id=owner_user_id,
                actor_role="operator",
            )
            approval = await approval_store.create(
                context=ToolExecutionContext(
                    user_id=owner_user_id,
                    access_role="operator",
                    session_name="demo",
                    run_id=job.job_id,
                    step_id="1",
                    route_mode="force_agent",
                ),
                tool_call_id="call-expired",
                tool_name="write_fixture",
                arguments_sha256="a" * 64,
            )
            await job_store.set_waiting_for_approval(
                job.job_id,
                final_response="waiting",
                pending_approval={
                    "approval_id": approval.approval_id,
                    "tool_name": approval.tool_name,
                },
            )
            now = now + timedelta(seconds=60)

            polled_job = await coordinator.get_job(job.job_id)
            self.assertIsNotNone(polled_job)
            self.assertEqual(
                "cancelled",
                polled_job.status if polled_job else "",
            )

            result = await coordinator.handle_user_turn(
                " Demo ",
                "hello after expiry",
                route_mode="chat_only",
                actor_user_id=owner_user_id,
                actor_role="user",
            )
            expired_job = await job_store.get(job.job_id)

            self.assertEqual("demo", result.session.name)
            self.assertTrue(result.completed)
            self.assertIsNotNone(expired_job)
            self.assertEqual("cancelled", expired_job.status if expired_job else "")
            self.assertIsNone(
                expired_job.pending_approval if expired_job else None
            )
            await coordinator.close()
            await approval_store.close()
            await durable_store.close()

    async def test_restart_reconciles_orphaned_pending_approval_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            owner_user_id = "owner-scope"
            job_path = workspace / "jobs.json"
            approval_store = ApprovalRequestStore(workspace / "approvals.sqlite3")
            durable_store = DurableRunStore(workspace / "runs.sqlite3")
            first_job_store = ConversationJobStore(job_path)
            job = await first_job_store.create(
                session_name="demo",
                prompt="write a file",
                immediate_response="working",
                role_name="default",
                route_mode="force_agent",
                actor_user_id=owner_user_id,
                actor_role="operator",
            )
            arguments = {"path": "result.txt"}
            tool_call = ToolCall(
                id="call-orphaned",
                name="write_fixture",
                arguments=json.dumps(arguments),
            )
            approval = await approval_store.create(
                context=ToolExecutionContext(
                    user_id=owner_user_id,
                    access_role="operator",
                    session_name="demo",
                    run_id=job.job_id,
                    step_id="1",
                    route_mode="force_agent",
                ),
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                arguments_sha256=tool_arguments_sha256(arguments),
            )
            agent_session_store = SessionStore(workspace / "agent_sessions")
            agent_session = agent_session_store.load_or_create_session("demo")
            agent_session.history = [
                LLMMessage(role="user", content="write a file"),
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
                    tool_call_id=tool_call.id,
                ),
                LLMMessage(
                    role="assistant",
                    content="Tool execution is waiting for operator approval.",
                ),
            ]
            agent_session_store.save_session(agent_session)

            restarted_job_store = ConversationJobStore(job_path)
            interrupted = await restarted_job_store.get(job.job_id)
            self.assertIsNotNone(interrupted)
            self.assertEqual("failed", interrupted.status if interrupted else "")
            role_registry = RoleCardRegistry.discover(project_root=workspace)
            runner = SessionAgentRunner(
                AgentCore(FakeRoleplayProvider()),
                agent_session_store,
            )
            coordinator = ConversationCoordinator(
                session_store=SessionStore(workspace / "sessions"),
                agent_runner=runner,
                decision_engine=DecisionEngine(),
                roleplay_engine=RoleplayEngine(
                    AgentCore(FakeRoleplayProvider()),
                    role_registry,
                ),
                role_registry=role_registry,
                job_store=restarted_job_store,
                approval_resume_service=ApprovalResumeService(
                    approval_store=approval_store,
                    durable_run_store=durable_store,
                    session_runner=runner,
                ),
            )
            try:
                with self.assertRaisesRegex(
                    SessionTurnConflictError,
                    "pending tool approval",
                ):
                    await coordinator.handle_user_turn(
                        "demo",
                        "do not overtake the recovered approval",
                        route_mode="chat_only",
                        actor_user_id=owner_user_id,
                        actor_role="user",
                    )
                reconciled = await coordinator.get_job(job.job_id)

                self.assertIsNotNone(reconciled)
                assert reconciled is not None
                self.assertEqual("waiting_for_approval", reconciled.status)
                self.assertEqual(
                    approval.approval_id,
                    reconciled.pending_approval["approval_id"],
                )
                persisted = await ConversationJobStore(job_path).get(job.job_id)
                self.assertIsNotNone(persisted)
                self.assertEqual(
                    "waiting_for_approval",
                    persisted.status if persisted else "",
                )
            finally:
                await coordinator.close()
                await approval_store.close()
                await durable_store.close()

    async def test_failed_job_invalidates_approval_missing_from_session(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            owner_user_id = "owner-scope"
            job_store = ConversationJobStore(workspace / "jobs.json")
            approval_store = ApprovalRequestStore(workspace / "approvals.sqlite3")
            durable_store = DurableRunStore(workspace / "runs.sqlite3")
            job = await job_store.create(
                session_name="demo",
                prompt="write a file",
                immediate_response="working",
                role_name="default",
                route_mode="force_agent",
                actor_user_id=owner_user_id,
                actor_role="operator",
            )
            arguments = {"path": "result.txt"}
            approval = await approval_store.create(
                context=ToolExecutionContext(
                    user_id=owner_user_id,
                    access_role="operator",
                    session_name="demo",
                    run_id=job.job_id,
                    step_id="1",
                    route_mode="force_agent",
                ),
                tool_call_id="call-not-persisted",
                tool_name="write_fixture",
                arguments_sha256=tool_arguments_sha256(arguments),
            )
            await job_store.set_failed(
                job.job_id,
                final_response="Session persistence failed.",
                error="simulated session persistence failure",
            )
            agent_session_store = SessionStore(workspace / "agent_sessions")
            agent_session_store.load_or_create_session("demo")
            role_registry = RoleCardRegistry.discover(project_root=workspace)
            runner = SessionAgentRunner(
                AgentCore(FakeRoleplayProvider()),
                agent_session_store,
            )
            coordinator = ConversationCoordinator(
                session_store=SessionStore(workspace / "sessions"),
                agent_runner=runner,
                decision_engine=DecisionEngine(),
                roleplay_engine=RoleplayEngine(
                    AgentCore(FakeRoleplayProvider()),
                    role_registry,
                ),
                role_registry=role_registry,
                job_store=job_store,
                approval_resume_service=ApprovalResumeService(
                    approval_store=approval_store,
                    durable_run_store=durable_store,
                    session_runner=runner,
                ),
            )
            try:
                refreshed_job = await coordinator.get_job(job.job_id)
                refreshed_approval = await approval_store.get(
                    approval.approval_id,
                    user_id=owner_user_id,
                )

                self.assertIsNotNone(refreshed_job)
                self.assertEqual(
                    "failed",
                    refreshed_job.status if refreshed_job else "",
                )
                self.assertIsNotNone(refreshed_approval)
                self.assertEqual(
                    "rejected",
                    refreshed_approval.status if refreshed_approval else "",
                )
                self.assertEqual(
                    "system:orphaned-session",
                    refreshed_approval.approved_by if refreshed_approval else "",
                )
                with self.assertRaisesRegex(
                    ApprovalValidationError,
                    "rejected",
                ):
                    await coordinator.approve_tool_approval(
                        approval.approval_id,
                        owner_user_id=owner_user_id,
                        actor_role="operator",
                    )
                next_turn = await coordinator.handle_user_turn(
                    "demo",
                    "continue after invalidation",
                    route_mode="chat_only",
                    actor_user_id=owner_user_id,
                    actor_role="user",
                )
                self.assertTrue(next_turn.completed)
            finally:
                await coordinator.close()
                await approval_store.close()
                await durable_store.close()

    def _build_coordinator(
        self,
        workspace: Path,
        *,
        agent_provider: LLMProvider | None = None,
        delegated_ack_enabled: bool = True,
        tool_registry_factory=None,
        job_store_path: Path | None = None,
    ) -> tuple[ConversationCoordinator, SessionStore]:
        session_store = SessionStore(workspace / "sessions")
        agent_session_store = SessionStore(workspace / "agent_sessions")
        role_registry = RoleCardRegistry.discover(project_root=workspace)
        coordinator = ConversationCoordinator(
            session_store=session_store,
            agent_runner=SessionAgentRunner(
                AgentCore(agent_provider or SlowAgentProvider()),
                agent_session_store,
                tool_registry_factory=tool_registry_factory,
            ),
            decision_engine=DecisionEngine(),
            roleplay_engine=RoleplayEngine(
                AgentCore(FakeRoleplayProvider()),
                role_registry,
            ),
            role_registry=role_registry,
            delegated_ack_enabled=delegated_ack_enabled,
            job_store=(
                ConversationJobStore(job_store_path)
                if job_store_path is not None
                else None
            ),
        )
        return coordinator, session_store

    def _never_awaited_warnings(
        self,
        caught: list[warnings.WarningMessage],
    ) -> list[warnings.WarningMessage]:
        return [
            warning
            for warning in caught
            if issubclass(warning.category, RuntimeWarning)
            and "was never awaited" in str(warning.message)
        ]

    async def _wait_for_job_to_settle(
        self,
        coordinator: ConversationCoordinator,
        job_id: str,
        *,
        timeout_seconds: float = 2.0,
    ):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        last_job = None
        while loop.time() < deadline:
            last_job = await coordinator.get_job(job_id)
            if last_job is not None and last_job.status != "running":
                return last_job
            await asyncio.sleep(0.01)

        status = "missing" if last_job is None else last_job.status
        self.fail(
            f"job {job_id!r} did not settle within {timeout_seconds:.1f}s "
            f"(last status: {status})"
        )
