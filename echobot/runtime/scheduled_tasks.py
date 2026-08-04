from __future__ import annotations

from collections.abc import Awaitable, Callable
from uuid import uuid4

from ..models import message_content_to_text
from ..orchestration import ConversationCoordinator, ConversationTurnRuntime
from ..orchestration.turn_runtime import apply_session_policy
from ..session_policy import SessionExecutionPolicy
from ..scheduling.cron import CronJob
from ..scheduling.heartbeat import current_heartbeat_runtime
from ..tools import ToolExecutionContext
from .session_runner import SessionAgentRunner


ScheduleNotifier = Callable[
    [str, str, str, str, SessionExecutionPolicy],
    Awaitable[None],
]
ScheduledTurnRuntimeResolver = Callable[
    [str],
    Awaitable[ConversationTurnRuntime],
]


def build_cron_job_executor(
    session_runner: SessionAgentRunner,
    coordinator: ConversationCoordinator,
    notify: ScheduleNotifier,
    *,
    turn_runtime_resolver: ScheduledTurnRuntimeResolver | None = None,
    owner_user_id: str = "local",
):
    async def execute(job: CronJob) -> str | None:
        turn_runtime = await _scheduled_turn_runtime(
            job,
            turn_runtime_resolver=turn_runtime_resolver,
        )
        effective_policy = turn_runtime.policy
        if job.payload.kind == "text":
            await session_runner.append_assistant_message(
                job.payload.session_name,
                job.payload.content,
            )
            visible_content = await coordinator.present_scheduled_notification(
                job.payload.session_name,
                job.payload.content,
            )
            await notify(
                job.payload.session_name,
                "cron",
                job.name,
                visible_content,
                effective_policy,
            )
            return visible_content

        if effective_policy.privacy_mode and turn_runtime.agent_provider is None:
            raise RuntimeError(
                "Privacy Mode scheduled run requires a policy-bound LLM provider",
            )
        execution_context = ToolExecutionContext(
            user_id=str(owner_user_id or "").strip() or "local",
            access_role="admin",
            session_name=job.payload.session_name,
            run_id=f"cron-{job.id}",
            route_mode="force_agent",
            privacy_mode=effective_policy.privacy_mode,
            scheduled_context=True,
        )
        execution = await session_runner.run_prompt(
            job.payload.session_name,
            job.payload.content,
            scheduled_context=True,
            execution_context=execution_context,
            provider=turn_runtime.agent_provider,
            temperature=turn_runtime.temperature,
            max_tokens=turn_runtime.max_tokens,
        )
        raw_content = message_content_to_text(
            execution.agent_result.response.message.content
        ).strip()
        if raw_content:
            visible_content = await coordinator.present_scheduled_notification(
                job.payload.session_name,
                raw_content,
            )
            await notify(
                job.payload.session_name,
                "cron",
                job.name,
                visible_content,
                effective_policy,
            )
            return visible_content or None
        return None

    return execute


async def _scheduled_turn_runtime(
    job: CronJob,
    *,
    turn_runtime_resolver: ScheduledTurnRuntimeResolver | None,
) -> ConversationTurnRuntime:
    current_runtime = (
        await turn_runtime_resolver(job.payload.session_name)
        if turn_runtime_resolver is not None
        else ConversationTurnRuntime(
            policy=SessionExecutionPolicy(privacy_mode=True),
        )
    )
    effective_policy = job.effective_policy(current_runtime.policy)
    return apply_session_policy(current_runtime, effective_policy)


def build_heartbeat_executor(
    session_runner: SessionAgentRunner,
    *,
    owner_user_id: str = "local",
):
    async def execute(tasks: str) -> str | None:
        heartbeat_runtime = current_heartbeat_runtime()
        session_name = "heartbeat"
        turn_runtime = ConversationTurnRuntime()
        if heartbeat_runtime is not None:
            session_name = heartbeat_runtime.session_name
            turn_runtime = heartbeat_runtime.turn_runtime
        if turn_runtime.policy.privacy_mode and turn_runtime.agent_provider is None:
            raise RuntimeError(
                "Privacy Mode heartbeat requires a policy-bound LLM provider",
            )
        execution_context = ToolExecutionContext(
            user_id=str(owner_user_id or "").strip() or "local",
            access_role="admin",
            session_name=session_name,
            run_id=f"heartbeat-{uuid4().hex}",
            route_mode="force_agent",
            privacy_mode=turn_runtime.policy.privacy_mode,
            scheduled_context=True,
        )
        execution = await session_runner.run_prompt(
            session_name,
            tasks,
            scheduled_context=True,
            execution_context=execution_context,
            provider=turn_runtime.agent_provider,
            temperature=turn_runtime.temperature,
            max_tokens=turn_runtime.max_tokens,
        )
        content = message_content_to_text(
            execution.agent_result.response.message.content
        ).strip()
        return content or None

    return execute
