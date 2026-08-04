from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any

from echobot.runtime.scheduled_tasks import (
    build_cron_job_executor,
    build_heartbeat_executor,
)
from echobot.orchestration import ConversationTurnRuntime
from echobot.runtime.session_policy import SessionExecutionPolicy
from echobot.scheduling.cron import (
    CronJob,
    CronPayload,
    CronSchedule,
    CronService,
)
from echobot.tools.policy import ToolExecutionContext
from echobot.models import ToolCall
from echobot.tools import ToolRegistry
from echobot.tools.cron import CronTool
from echobot.scheduling.heartbeat import (
    HeartbeatRuntimeContext,
    bind_heartbeat_runtime,
)


def _scheduled_job(*, policy_snapshot: dict[str, Any] | None) -> CronJob:
    return CronJob(
        id="job-1",
        name="private scheduled task",
        schedule=CronSchedule(kind="every", every_seconds=60),
        payload=CronPayload(
            kind="agent",
            content="run the scheduled task",
            session_name="private-session",
        ),
        policy_snapshot=policy_snapshot,
    )


class _RecordingSessionRunner:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run_prompt(self, session_name: str, prompt: str, **kwargs: Any):
        self.calls.append(
            {
                "session_name": session_name,
                "prompt": prompt,
                **kwargs,
            }
        )
        return SimpleNamespace(
            agent_result=SimpleNamespace(
                response=SimpleNamespace(
                    message=SimpleNamespace(content="scheduled response"),
                ),
            ),
        )


class _RecordingCoordinator:
    def __init__(self) -> None:
        self.notifications: list[tuple[str, str]] = []

    async def present_scheduled_notification(
        self,
        session_name: str,
        content: str,
    ) -> str:
        self.notifications.append((session_name, content))
        return content


class _PrivateProvider:
    private_network_enforced = True

    def for_private_network_only(self):
        return self


class ScheduledSessionPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_uses_bound_session_runtime(self) -> None:
        runner = _RecordingSessionRunner()
        provider = _PrivateProvider()
        runtime = ConversationTurnRuntime(
            agent_provider=provider,
            temperature=0.25,
            max_tokens=321,
            policy=SessionExecutionPolicy(privacy_mode=True),
        )
        executor = build_heartbeat_executor(runner, owner_user_id="owner")

        with bind_heartbeat_runtime(
            HeartbeatRuntimeContext(
                session_name="private-session",
                turn_runtime=runtime,
            ),
        ):
            result = await executor("check local state")

        self.assertEqual("scheduled response", result)
        self.assertEqual(1, len(runner.calls))
        call = runner.calls[0]
        self.assertEqual("private-session", call["session_name"])
        self.assertIs(provider, call["provider"])
        self.assertEqual(0.25, call["temperature"])
        self.assertEqual(321, call["max_tokens"])
        context = call["execution_context"]
        self.assertEqual("owner", context.user_id)
        self.assertEqual("private-session", context.session_name)
        self.assertTrue(context.privacy_mode)
        self.assertTrue(context.scheduled_context)

    async def test_private_heartbeat_without_bound_provider_fails_closed(self) -> None:
        runner = _RecordingSessionRunner()
        executor = build_heartbeat_executor(runner)
        runtime = ConversationTurnRuntime(
            policy=SessionExecutionPolicy(privacy_mode=True),
        )

        with bind_heartbeat_runtime(
            HeartbeatRuntimeContext(
                session_name="private-session",
                turn_runtime=runtime,
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "policy-bound"):
                await executor("must remain private")

        self.assertEqual([], runner.calls)

    async def test_cron_tool_captures_originating_tool_policy(self) -> None:
        with TemporaryDirectory() as temp_dir:
            service = CronService(Path(temp_dir) / "cron-jobs.json")
            context = ToolExecutionContext(
                user_id="owner",
                access_role="admin",
                session_name="private-session",
                run_id="run-1",
                privacy_mode=True,
            )
            registry = ToolRegistry(
                [CronTool(service, session_name="private-session")],
                execution_context=context,
            )

            result = await registry.execute(
                ToolCall(
                    id="cron-1",
                    name="cron",
                    arguments=(
                        '{"action":"add","content":"private task",'
                        '"every_seconds":60}'
                    ),
                ),
            )
            jobs = await service.list_jobs()

        self.assertFalse(result.is_error)
        self.assertEqual(1, len(jobs))
        self.assertTrue(
            SessionExecutionPolicy.from_snapshot(
                jobs[0].policy_snapshot,
            ).privacy_mode,
        )

    async def test_cron_tool_cannot_schedule_a_different_session(self) -> None:
        with TemporaryDirectory() as temp_dir:
            service = CronService(Path(temp_dir) / "cron-jobs.json")
            registry = ToolRegistry(
                [CronTool(service, session_name="origin")],
                execution_context=ToolExecutionContext(
                    user_id="owner",
                    access_role="admin",
                    session_name="origin",
                    run_id="run-1",
                    privacy_mode=True,
                ),
            )

            result = await registry.execute(
                ToolCall(
                    id="cron-2",
                    name="cron",
                    arguments=(
                        '{"action":"add","content":"cross",'
                        '"session_name":"other","every_seconds":60}'
                    ),
                ),
            )

        self.assertTrue(result.is_error)
        self.assertIn("different Session", result.content)

    async def test_cron_service_captures_versioned_policy_snapshot(self) -> None:
        private_policy = SessionExecutionPolicy(privacy_mode=True)

        with TemporaryDirectory() as temp_dir:
            service = CronService(Path(temp_dir) / "cron-jobs.json")
            job = await service.add_job(
                name="private task",
                schedule=CronSchedule(kind="every", every_seconds=60),
                payload=CronPayload(
                    content="do private work",
                    session_name="private-session",
                ),
                policy=private_policy,
            )

            self.assertEqual(private_policy.to_snapshot(), job.policy_snapshot)
            self.assertEqual(1, job.policy_snapshot["version"])

    def test_legacy_missing_policy_snapshot_fails_closed(self) -> None:
        job = _scheduled_job(policy_snapshot=None)

        effective = job.effective_policy(SessionExecutionPolicy())

        self.assertTrue(effective.privacy_mode)

    def test_invalid_policy_snapshot_fails_closed(self) -> None:
        job = _scheduled_job(
            policy_snapshot={"version": 999, "privacy_mode": False},
        )

        effective = job.effective_policy(SessionExecutionPolicy())

        self.assertTrue(effective.privacy_mode)

    def test_retry_uses_strictest_saved_and_current_policy(self) -> None:
        saved_policy = SessionExecutionPolicy(privacy_mode=True)
        current_policy = SessionExecutionPolicy(privacy_mode=False)
        job = _scheduled_job(policy_snapshot=saved_policy.to_snapshot())

        effective = job.effective_policy(current_policy)

        self.assertTrue(effective.privacy_mode)
        self.assertEqual(saved_policy.to_snapshot(), effective.to_snapshot())

    async def test_scheduled_execution_passes_privacy_to_llm_and_tools(self) -> None:
        private_policy = SessionExecutionPolicy(privacy_mode=True)
        runner = _RecordingSessionRunner()
        coordinator = _RecordingCoordinator()
        notifications: list[tuple[str, str, str, str, bool]] = []

        async def notify(
            session_name: str,
            source: str,
            job_name: str,
            content: str,
            policy: SessionExecutionPolicy,
        ) -> None:
            notifications.append(
                (session_name, source, job_name, content, policy.privacy_mode),
            )

        async def resolve_turn_runtime(_session_name: str) -> ConversationTurnRuntime:
            return ConversationTurnRuntime(
                agent_provider=_PrivateProvider(),
                policy=SessionExecutionPolicy(),
            )

        execute = build_cron_job_executor(
            runner,
            coordinator,
            notify,
            turn_runtime_resolver=resolve_turn_runtime,
        )

        result = await execute(
            _scheduled_job(policy_snapshot=private_policy.to_snapshot()),
        )

        self.assertEqual("scheduled response", result)
        self.assertEqual(1, len(runner.calls))
        call = runner.calls[0]
        execution_context = call["execution_context"]
        self.assertIsInstance(execution_context, ToolExecutionContext)
        self.assertTrue(execution_context.privacy_mode)
        self.assertTrue(call["provider"].private_network_enforced)
        self.assertEqual(
            [
                (
                    "private-session",
                    "cron",
                    "private scheduled task",
                    "scheduled response",
                    True,
                )
            ],
            notifications,
        )


if __name__ == "__main__":
    unittest.main()
