from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from ..atomic_files import AtomicWriteCommitUncertainError
from ..concurrency import AsyncReentrantLock
from ..models import (
    FileInput,
    ImageInput,
    LLMMessage,
    MessageContent,
    TEXT_CONTENT_BLOCK_TYPE,
    build_user_message_content,
    is_message_content_empty,
    message_content_blocks,
    message_content_to_text,
    normalize_message_content,
)
from ..runtime.session_runner import (
    SessionAgentRunner,
    continuation_response_sha256,
)
from ..session_policy import SessionExecutionPolicy
from ..runtime.sessions import ChatSession, SessionStore, normalize_session_name
from ..tools import ToolExecutionContext
from ..tools import ApprovalRequest, ApprovalValidationError
from .approval_resume import (
    ApprovalResumeService,
    ContinuationRetryAuthorization,
    ToolResultReconciliationAuthorization,
)
from .approval_coordinator import ApprovalCoordinatorMixin
from .job_coordinator import JobCoordinatorMixin
from .session_coordinator import SessionCoordinatorMixin
from .conversation_state import (
    AGENT_HANDOFF_MAX_MESSAGE_CHARS,
    AGENT_HANDOFF_MAX_MESSAGES,
    AGENT_HANDOFF_MAX_TOTAL_CHARS,
    MAX_VISIBLE_FINALIZATION_MARKERS as _MAX_VISIBLE_FINALIZATION_MARKERS,
    PENDING_USER_INPUT_METADATA_KEY,
    VISIBLE_FINALIZATIONS_METADATA_KEY as _VISIBLE_FINALIZATIONS_METADATA_KEY,
    approval_visible_finalization_status as _approval_visible_finalization_status,
    build_agent_handoff_text as _build_agent_handoff_text,
    build_pending_user_input_continuation_text as _build_pending_user_input_continuation_text,
    build_visible_response_content as _build_visible_response_content,
    clear_pending_user_input as _clear_pending_user_input,
    extract_scheduled_cron_job as _extract_scheduled_cron_job,
    forced_agent_decision_for_pending_input as _forced_agent_decision_for_pending_input,
    message_content_sha256 as _message_content_sha256,
    normalize_pending_user_input as _normalize_pending_user_input,
    pending_user_input_from_metadata as _pending_user_input_from_metadata,
    pending_user_input_job_policy as _pending_user_input_job_policy,
    remember_visible_finalization as _remember_visible_finalization,
    set_pending_user_input as _set_pending_user_input,
    visible_finalization_marker as _visible_finalization_marker,
)
from .decision import DecisionEngine
from .jobs import (
    JOB_CANCELLED_TEXT,
    CompletionCallback,
    ConversationJob,
    ConversationJobStore,
    OrchestratedTurnResult,
    job_can_retry,
)
from .response_language import response_language_instruction
from .roleplay import RoleplayEngine, ScheduledCronJobInfo, StreamCallback
from .route_modes import (
    RouteMode,
    route_mode_from_metadata,
    set_route_mode,
)
from .roles import RoleCard, RoleCardRegistry, role_name_from_metadata, set_role_name
from .turn_runtime import (
    ConversationTurnRuntime,
    TurnRuntimeResolver,
    apply_session_policy,
)


BackgroundJobFactory = Callable[[], Awaitable[None]]
APPROVAL_EXPIRED_TEXT = "Tool approval expired before execution."
APPROVAL_WAITING_TEXT = "Tool execution is waiting for operator approval."


class SessionTurnConflictError(RuntimeError):
    """Raised when a new turn would overtake active session work."""


class ConversationCoordinator(
    ApprovalCoordinatorMixin,
    JobCoordinatorMixin,
    SessionCoordinatorMixin,
):
    def __init__(
        self,
        *,
        session_store: SessionStore,
        agent_runner: SessionAgentRunner,
        decision_engine: DecisionEngine,
        roleplay_engine: RoleplayEngine,
        role_registry: RoleCardRegistry,
        delegated_ack_enabled: bool = True,
        job_store: ConversationJobStore | None = None,
        turn_runtime_resolver: TurnRuntimeResolver | None = None,
        approval_resume_service: ApprovalResumeService | None = None,
    ) -> None:
        self._session_store = session_store
        self._agent_runner = agent_runner
        self._decision_engine = decision_engine
        self._roleplay_engine = roleplay_engine
        self._role_registry = role_registry
        self._delegated_ack_enabled = delegated_ack_enabled
        self._jobs = job_store or ConversationJobStore()
        self._turn_runtime_resolver = turn_runtime_resolver
        self._approval_resume_service = approval_resume_service
        self._session_locks: dict[str, AsyncReentrantLock] = {}
        self._session_locks_guard = asyncio.Lock()
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._job_tasks: dict[str, asyncio.Task[None]] = {}
        self._deleted_sessions: set[str] = set()
        self._session_deletion_generations: dict[str, int] = {}
        self._deleted_sessions_guard = asyncio.Lock()

    @property
    def delegated_ack_enabled(self) -> bool:
        return self._delegated_ack_enabled

    def set_delegated_ack_enabled(self, enabled: bool) -> None:
        self._delegated_ack_enabled = bool(enabled)

    def set_llm_provider(
        self,
        provider,
        *,
        update_decision: bool = True,
        update_roleplay: bool = True,
    ) -> None:
        self._agent_runner.set_provider(provider)
        if update_decision:
            self._decision_engine.set_provider(provider)
        if update_roleplay:
            self._roleplay_engine.set_provider(provider)

    def set_turn_runtime_resolver(
        self,
        resolver: TurnRuntimeResolver | None,
    ) -> None:
        self._turn_runtime_resolver = resolver

    def set_generation_defaults(
        self,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self._agent_runner.set_generation_defaults(
            temperature=temperature,
            max_tokens=max_tokens,
        )
        self._roleplay_engine.set_generation_defaults(
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def handle_user_turn(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls: list[ImageInput] | None = None,
        file_attachments: list[FileInput] | None = None,
        role_name: str | None = None,
        route_mode: RouteMode | None = None,
        response_language: str | None = None,
        actor_user_id: str = "local",
        actor_role: str = "user",
        completion_callback: CompletionCallback | None = None,
        retry_of_job_id: str | None = None,
        attempt: int = 1,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> OrchestratedTurnResult:
        return await self.handle_user_turn_stream(
            session_name,
            prompt,
            image_urls=image_urls,
            file_attachments=file_attachments,
            role_name=role_name,
            route_mode=route_mode,
            response_language=response_language,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
            completion_callback=completion_callback,
            retry_of_job_id=retry_of_job_id,
            attempt=attempt,
            minimum_policy=minimum_policy,
        )

    async def handle_user_turn_stream(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls: list[ImageInput] | None = None,
        file_attachments: list[FileInput] | None = None,
        role_name: str | None = None,
        route_mode: RouteMode | None = None,
        response_language: str | None = None,
        actor_user_id: str = "local",
        actor_role: str = "user",
        completion_callback: CompletionCallback | None = None,
        on_chunk: StreamCallback | None = None,
        retry_of_job_id: str | None = None,
        attempt: int = 1,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> OrchestratedTurnResult:
        session_name = normalize_session_name(session_name)
        chunk_handler = on_chunk or _discard_stream_chunk
        lock = await self._session_lock(session_name)
        async with lock:
            if await self._is_session_deleted(session_name):
                raise RuntimeError(f"Session is deleted: {session_name}")
            await self._reconcile_session_approval_jobs(
                owner_user_id=actor_user_id,
                session_name=session_name,
            )
            running_jobs = await self._jobs.list_for_session(
                session_name,
                status="running",
            )
            if running_jobs:
                raise SessionTurnConflictError(
                    "Session has an active agent job; wait for it to finish "
                    "before starting another turn."
                )
            pending_approvals = await self._jobs.list_for_session(
                session_name,
                status="waiting_for_approval",
            )
            if pending_approvals:
                raise SessionTurnConflictError(
                    "Session has a pending tool approval; resolve it before "
                    "starting another turn."
                )
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            await asyncio.to_thread(
                self._session_store.set_current_session,
                session.name,
            )
            role_card = self._resolve_turn_role(session, role_name)
            pending_user_input = _pending_user_input_from_metadata(session.metadata)
            effective_minimum_policy = minimum_policy
            if pending_user_input is not None:
                pending_policy = await _pending_user_input_job_policy(
                    self._jobs,
                    session.name,
                    pending_user_input,
                )
                effective_minimum_policy = (
                    pending_policy
                    if effective_minimum_policy is None
                    else effective_minimum_policy.strictest(pending_policy)
                )
            turn_runtime = await self._resolve_turn_runtime(
                session.name,
                role_card.name,
            )
            if effective_minimum_policy is not None:
                turn_runtime = apply_session_policy(
                    turn_runtime,
                    effective_minimum_policy,
                )
            decision_engine = self._decision_engine.for_provider(
                turn_runtime.decision_provider,
            )
            roleplay_engine = self._roleplay_engine.for_turn(
                provider=turn_runtime.roleplay_provider,
                temperature=turn_runtime.temperature,
                max_tokens=turn_runtime.max_tokens,
            )
            resolved_route_mode = self._resolve_turn_route_mode(session, route_mode)
            if pending_user_input is None:
                decision = await decision_engine.decide(
                    prompt,
                    history=list(session.history[-8:]),
                    route_mode=resolved_route_mode,
                )
            else:
                decision = _forced_agent_decision_for_pending_input()

            if not decision.requires_agent:
                response_text = await roleplay_engine.stream_chat_reply(
                    session=session,
                    user_input=prompt,
                    image_urls=image_urls,
                    file_attachments=file_attachments,
                    role_card=role_card,
                    on_chunk=chunk_handler,
                    response_language=response_language,
                )
                session.history.extend(
                    [
                        LLMMessage(
                            role="user",
                            content=build_user_message_content(
                                prompt,
                                image_urls,
                                file_attachments,
                            ),
                        ),
                        LLMMessage(role="assistant", content=response_text),
                    ]
                )
                await asyncio.to_thread(self._session_store.save_session, session)
                return OrchestratedTurnResult(
                    session=session,
                    response_text=response_text,
                    delegated=False,
                    completed=True,
                    response_content=response_text,
                    role_name=role_card.name,
                    steps=1,
                    compressed_summary=session.compressed_summary,
                )

            immediate_response = ""
            if self._delegated_ack_enabled and pending_user_input is None:
                immediate_response = await roleplay_engine.delegated_ack(
                    session=session,
                    user_input=prompt,
                    image_urls=image_urls,
                    file_attachments=file_attachments,
                    role_card=role_card,
                    response_language=response_language,
                )
            handoff_text = _build_agent_handoff_text(
                session=session,
            )
            continuation_text = _build_pending_user_input_continuation_text(
                pending_user_input,
            )
            create_trace_run_id = getattr(
                self._agent_runner,
                "create_trace_run_id",
                None,
            )
            trace_run_id = (
                create_trace_run_id()
                if callable(create_trace_run_id)
                else None
            )
            candidate_job_id = uuid.uuid4().hex
            try:
                job = await self._jobs.create(
                    job_id=candidate_job_id,
                    session_name=session.name,
                    prompt=prompt,
                    immediate_response=immediate_response,
                    role_name=role_card.name,
                    route_mode=resolved_route_mode,
                    image_urls=image_urls or [],
                    file_attachments=file_attachments or [],
                    response_language=response_language or "",
                    actor_user_id=actor_user_id,
                    actor_role=actor_role,
                    trace_run_id=trace_run_id,
                    attempt=attempt,
                    retry_of_job_id=retry_of_job_id,
                    policy_snapshot=turn_runtime.policy.to_snapshot(),
                )
            except AtomicWriteCommitUncertainError:
                uncertain_job = await self._jobs.get(candidate_job_id)
                if uncertain_job is not None:
                    await self._jobs.set_failed(
                        candidate_job_id,
                        final_response="Job creation durability is uncertain.",
                        error="Job creation durability is uncertain; work was not started.",
                    )
                raise
            session.history.append(
                LLMMessage(
                    role="user",
                    content=build_user_message_content(
                        prompt,
                        image_urls,
                        file_attachments,
                    ),
                )
            )
            if immediate_response.strip():
                session.history.append(
                    LLMMessage(role="assistant", content=immediate_response)
                )
            if pending_user_input is not None:
                session.metadata = _clear_pending_user_input(session.metadata)
            try:
                await asyncio.to_thread(
                    self._session_store.save_session,
                    session,
                )
            except Exception as exc:
                await self._jobs.set_failed(
                    job.job_id,
                    final_response="Agent turn could not be persisted.",
                    error=str(exc),
                )
                raise
            self._start_background_job(
                job.job_id,
                lambda: self._run_agent_job(
                    job.job_id,
                    session_name=session.name,
                    prompt=prompt,
                    image_urls=image_urls,
                    file_attachments=file_attachments,
                    handoff_text=handoff_text,
                    continuation_text=continuation_text,
                    response_language=response_language,
                    trace_run_id=trace_run_id,
                    completion_callback=completion_callback,
                    roleplay_engine=roleplay_engine,
                    turn_runtime=turn_runtime,
                    actor_user_id=job.actor_user_id,
                    actor_role=job.actor_role,
                    route_mode=job.route_mode,
                ),
            )
            if immediate_response.strip():
                await chunk_handler(immediate_response)
            return OrchestratedTurnResult(
                session=session,
                response_text=immediate_response,
                delegated=True,
                completed=False,
                response_content=immediate_response,
                job_id=job.job_id,
                status=job.status,
                role_name=role_card.name,
                steps=0,
                compressed_summary=session.compressed_summary,
            )

    async def load_session(self, session_name: str) -> ChatSession:
        lock = await self._session_lock(session_name)
        async with lock:
            return await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )

    async def session_lock(self, session_name: str) -> AsyncReentrantLock:
        """Return the shared mutation lock for one conversation Session."""
        return await self._session_lock(session_name)

    async def set_session_role(self, session_name: str, role_name: str) -> ChatSession:
        role_card = self._role_registry.require(role_name)
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            session.metadata = set_role_name(session.metadata, role_card.name)
            await asyncio.to_thread(self._session_store.save_session, session)
            await asyncio.to_thread(
                self._session_store.set_current_session,
                session.name,
            )
            return session

    async def current_role_name(self, session_name: str) -> str:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            role_name = role_name_from_metadata(session.metadata)
            try:
                role_card = self._role_registry.require(role_name)
            except ValueError:
                role_card = self._role_registry.require(None)
                session.metadata = set_role_name(session.metadata, role_card.name)
                await asyncio.to_thread(self._session_store.save_session, session)
            return role_card.name

    async def set_session_route_mode(
        self,
        session_name: str,
        route_mode: RouteMode,
    ) -> ChatSession:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            session.metadata = set_route_mode(session.metadata, route_mode)
            await asyncio.to_thread(self._session_store.save_session, session)
            await asyncio.to_thread(
                self._session_store.set_current_session,
                session.name,
            )
            return session

    async def current_route_mode(self, session_name: str) -> RouteMode:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            route_mode = route_mode_from_metadata(session.metadata)
            session.metadata = set_route_mode(session.metadata, route_mode)
            await asyncio.to_thread(self._session_store.save_session, session)
            return route_mode

    def available_roles(self) -> list[str]:
        return self._role_registry.names()

    async def close(self) -> None:
        job_ids = list(self._job_tasks)
        tasks = list(self._background_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for job_id in job_ids:
            await self._mark_job_cancelled(job_id)
        self._background_tasks.clear()
        self._job_tasks.clear()

    async def _append_visible_assistant_message(
        self,
        session_name: str,
        content: str,
        *,
        idempotency_key: str | None = None,
        source_result_sha256: str = "",
    ) -> None:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            if idempotency_key:
                existing = _visible_finalization_marker(
                    session,
                    idempotency_key,
                    source_result_sha256=source_result_sha256,
                )
                if existing is not None:
                    return
            session.history.append(LLMMessage(role="assistant", content=content))
            if idempotency_key:
                _remember_visible_finalization(
                    session,
                    idempotency_key=idempotency_key,
                    message_index=len(session.history) - 1,
                    source_result_sha256=source_result_sha256,
                    role_name="",
                )
            await asyncio.to_thread(self._session_store.save_session, session)

    async def _run_agent_job(
        self,
        job_id: str,
        *,
        session_name: str,
        prompt: str,
        image_urls: list[ImageInput] | None,
        file_attachments: list[FileInput] | None,
        handoff_text: str | None,
        continuation_text: str | None,
        response_language: str | None,
        trace_run_id: str | None,
        completion_callback: CompletionCallback | None,
        roleplay_engine: RoleplayEngine,
        turn_runtime: ConversationTurnRuntime,
        actor_user_id: str,
        actor_role: str,
        route_mode: str,
    ) -> None:
        visible_role_name = ""
        try:
            run_prompt_kwargs: dict[str, Any] = {
                "scheduled_context": False,
                "transient_system_messages": (
                    [
                        message
                        for message in [
                            response_language_instruction(response_language),
                            continuation_text,
                            handoff_text,
                        ]
                        if message and message.strip()
                    ]
                    or None
                ),
                "image_urls": image_urls,
                "file_attachments": file_attachments,
                "trace_run_id": trace_run_id,
                "temperature": turn_runtime.temperature,
                "max_tokens": turn_runtime.max_tokens,
                "execution_context": ToolExecutionContext(
                    user_id=actor_user_id,
                    access_role=actor_role,
                    session_name=session_name,
                    run_id=job_id,
                    route_mode=str(route_mode or "force_agent"),
                    privacy_mode=turn_runtime.policy.privacy_mode,
                ),
            }
            if turn_runtime.agent_provider is not None:
                run_prompt_kwargs["provider"] = turn_runtime.agent_provider

            execution = await self._agent_runner.run_prompt(
                session_name,
                prompt,
                **run_prompt_kwargs,
            )
            raw_content = message_content_to_text(
                execution.agent_result.response.message.content
            ).strip()
            outbound_content_blocks = list(
                execution.agent_result.outbound_content_blocks or []
            )
            awaiting_user_input = execution.agent_result.status == "waiting_for_input"
            awaiting_approval = execution.agent_result.status == "waiting_for_approval"
            scheduled_job = _extract_scheduled_cron_job(
                execution.agent_result.new_messages,
            )
            final_text, final_content, visible_role_name = await self._finalize_visible_result(
                session_name,
                prompt=prompt,
                image_urls=image_urls,
                file_attachments=file_attachments,
                raw_content=raw_content,
                is_error=False,
                scheduled_job=scheduled_job,
                outbound_content_blocks=outbound_content_blocks,
                bypass_roleplay=awaiting_user_input or awaiting_approval,
                direct_response_content=(
                    execution.agent_result.response.message.content
                    if awaiting_user_input or awaiting_approval
                    else ""
                ),
                pending_user_input=(
                    execution.agent_result.pending_user_input
                    if awaiting_user_input
                    else None
                ),
                pending_user_input_job_id=(job_id if awaiting_user_input else None),
                response_language=response_language,
                roleplay_engine=roleplay_engine,
            )
            if awaiting_user_input:
                job = await self._jobs.set_waiting_for_input(
                    job_id,
                    final_response=final_text,
                    final_response_content=final_content,
                    steps=execution.agent_result.steps,
                    pending_user_input=execution.agent_result.pending_user_input,
                )
            elif awaiting_approval:
                job = await self._jobs.set_waiting_for_approval(
                    job_id,
                    final_response=final_text,
                    final_response_content=final_content,
                    steps=execution.agent_result.steps,
                    pending_approval=execution.agent_result.pending_user_input,
                )
            else:
                job = await self._jobs.set_completed(
                    job_id,
                    final_response=final_text,
                    final_response_content=final_content,
                    steps=execution.agent_result.steps,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_text = str(exc)
            final_text, final_content, visible_role_name = await self._finalize_visible_result(
                session_name,
                prompt=prompt,
                image_urls=image_urls,
                file_attachments=file_attachments,
                raw_content=error_text,
                is_error=True,
                response_language=response_language,
                roleplay_engine=roleplay_engine,
            )
            job = await self._jobs.set_failed(
                job_id,
                final_response=final_text,
                final_response_content=final_content,
                error=error_text,
            )

        if job is None:
            return
        if not job.final_response.strip():
            return
        if completion_callback is None:
            return

        await completion_callback(
            ConversationJob(
                job_id=job.job_id,
                session_name=job.session_name,
                prompt=job.prompt,
                immediate_response=job.immediate_response,
                role_name=visible_role_name or job.role_name,
                status=job.status,
                created_at=job.created_at,
                updated_at=job.updated_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                trace_run_id=job.trace_run_id,
                route_mode=job.route_mode,
                attempt=job.attempt,
                retry_of_job_id=job.retry_of_job_id,
                policy_snapshot=job.policy_snapshot,
                image_urls=job.image_urls,
                file_attachments=job.file_attachments,
                final_response=job.final_response,
                final_response_content=job.final_response_content,
                error=job.error,
                steps=job.steps,
                pending_user_input=job.pending_user_input,
                pending_approval=job.pending_approval,
                response_language=job.response_language,
            )
        )

    async def _finalize_visible_result(
        self,
        session_name: str,
        *,
        prompt: str,
        image_urls: list[ImageInput] | None = None,
        file_attachments: list[FileInput] | None = None,
        raw_content: str,
        is_error: bool,
        scheduled_job: ScheduledCronJobInfo | None = None,
        outbound_content_blocks: list[dict[str, Any]] | None = None,
        bypass_roleplay: bool = False,
        direct_response_content: MessageContent = "",
        pending_user_input: dict[str, Any] | None = None,
        pending_user_input_job_id: str | None = None,
        response_language: str | None = None,
        roleplay_engine: RoleplayEngine | None = None,
        idempotency_key: str | None = None,
        source_result_sha256: str = "",
    ) -> tuple[str, MessageContent, str]:
        active_roleplay_engine = roleplay_engine or self._roleplay_engine
        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return "", "", ""
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            if idempotency_key:
                existing = _visible_finalization_marker(
                    session,
                    idempotency_key,
                    source_result_sha256=source_result_sha256,
                )
                if existing is not None:
                    return (
                        message_content_to_text(existing["content"]).strip(),
                        existing["content"],
                        existing["role_name"],
                    )
            role_card = self._resolve_session_role(session)
            metadata_changed = False
            normalized_pending_user_input = _normalize_pending_user_input(
                pending_user_input
            )
            if normalized_pending_user_input is not None:
                normalized_pending_user_input["job_id"] = str(
                    pending_user_input_job_id or "",
                ).strip()
                session.metadata = _set_pending_user_input(
                    session.metadata,
                    normalized_pending_user_input,
                )
                metadata_changed = True
            if bypass_roleplay:
                lead_in_text = ""
                if normalized_pending_user_input is not None:
                    lead_in_text = await active_roleplay_engine.present_user_input_request(
                        session=session,
                        follow_up_prompt=normalized_pending_user_input["prompt"],
                        choices=list(normalized_pending_user_input.get("choices") or []),
                        why_needed=str(
                            normalized_pending_user_input.get("why_needed", "")
                        ),
                        role_card=role_card,
                        response_language=response_language,
                    )
                final_content = _build_visible_response_content(
                    text=lead_in_text,
                    base_content=direct_response_content,
                    outbound_content_blocks=outbound_content_blocks,
                )
            elif raw_content.strip():
                if is_error:
                    final_text = await active_roleplay_engine.present_agent_failure(
                        session=session,
                        user_input=prompt,
                        error_text=raw_content,
                        image_urls=image_urls,
                        file_attachments=file_attachments,
                        role_card=role_card,
                        response_language=response_language,
                    )
                elif scheduled_job is not None:
                    final_text = (
                        await active_roleplay_engine.present_scheduled_setup_result(
                            session=session,
                            user_input=prompt,
                            agent_output=raw_content,
                            image_urls=image_urls,
                            file_attachments=file_attachments,
                            scheduled_job=scheduled_job,
                            role_card=role_card,
                            response_language=response_language,
                        )
                    )
                else:
                    final_text = await active_roleplay_engine.present_agent_result(
                        session=session,
                        user_input=prompt,
                        agent_output=raw_content,
                        image_urls=image_urls,
                        file_attachments=file_attachments,
                        role_card=role_card,
                        response_language=response_language,
                    )
            else:
                final_text = ""

            if not bypass_roleplay:
                final_content = _build_visible_response_content(
                    final_text,
                    outbound_content_blocks=outbound_content_blocks,
                )
            appended_message = False
            if not is_message_content_empty(final_content):
                session.history.append(
                    LLMMessage(role="assistant", content=final_content)
                )
                appended_message = True
            if idempotency_key:
                _remember_visible_finalization(
                    session,
                    idempotency_key=idempotency_key,
                    message_index=(len(session.history) - 1 if appended_message else -1),
                    source_result_sha256=source_result_sha256,
                    role_name=role_card.name,
                )
                metadata_changed = True
            if appended_message or metadata_changed:
                await asyncio.to_thread(self._session_store.save_session, session)
            return (
                message_content_to_text(final_content).strip(),
                final_content,
                role_card.name,
            )

    async def _session_lock(self, session_name: str) -> AsyncReentrantLock:
        session_name = normalize_session_name(session_name)
        async with self._session_locks_guard:
            lock = self._session_locks.get(session_name)
            if lock is None:
                lock = AsyncReentrantLock()
                self._session_locks[session_name] = lock
            return lock

    async def _is_session_deleted(self, session_name: str) -> bool:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            return session_name in self._deleted_sessions

    async def _resolve_turn_runtime(
        self,
        session_name: str,
        role_name: str,
    ) -> ConversationTurnRuntime:
        if self._turn_runtime_resolver is None:
            return ConversationTurnRuntime()
        runtime = await self._turn_runtime_resolver(session_name, role_name)
        if not isinstance(runtime, ConversationTurnRuntime):
            raise RuntimeError("Turn runtime resolver returned an invalid value")
        return runtime

    def _start_background_job(
        self,
        job_id: str,
        coroutine_factory: BackgroundJobFactory,
    ) -> None:
        task = asyncio.create_task(
            self._run_after_yield(coroutine_factory),
            name=f"echobot_conversation_job_{job_id}",
        )
        self._background_tasks.add(task)
        self._job_tasks[job_id] = task

        def cleanup(done_task: asyncio.Task[None]) -> None:
            self._background_tasks.discard(done_task)
            if self._job_tasks.get(job_id) is done_task:
                self._job_tasks.pop(job_id, None)

        task.add_done_callback(cleanup)

    async def _run_after_yield(
        self,
        coroutine_factory: BackgroundJobFactory,
    ) -> None:
        await asyncio.sleep(0)
        await coroutine_factory()


async def _discard_stream_chunk(_chunk: str) -> None:
    return None
