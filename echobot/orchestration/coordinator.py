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
from ..runtime.session_policy import SessionExecutionPolicy
from ..runtime.sessions import ChatSession, SessionStore, normalize_session_name
from ..tools import ToolExecutionContext
from ..tools import ApprovalRequest, ApprovalValidationError
from .approval_resume import (
    ApprovalResumeService,
    ContinuationRetryAuthorization,
    ToolResultReconciliationAuthorization,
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
AGENT_HANDOFF_MAX_MESSAGES = 6
AGENT_HANDOFF_MAX_TOTAL_CHARS = 6000
AGENT_HANDOFF_MAX_MESSAGE_CHARS = 1800
PENDING_USER_INPUT_METADATA_KEY = "pending_user_input"
APPROVAL_EXPIRED_TEXT = "Tool approval expired before execution."
APPROVAL_WAITING_TEXT = "Tool execution is waiting for operator approval."
_VISIBLE_FINALIZATIONS_METADATA_KEY = "visible_finalizations"
_MAX_VISIBLE_FINALIZATION_MARKERS = 100


class SessionTurnConflictError(RuntimeError):
    """Raised when a new turn would overtake active session work."""


class ConversationCoordinator:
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

    async def get_job(self, job_id: str) -> ConversationJob | None:
        job = await self._jobs.get(job_id)
        if job is None:
            return None
        return await self._refresh_job_approval_state(job)

    async def list_jobs(
        self,
        *,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[ConversationJob]:
        candidates = await self._jobs.list_jobs(
            session_name=session_name,
            limit=max(int(limit), 100),
        )
        for job in candidates:
            await self._refresh_job_approval_state(job)
        return await self._jobs.list_jobs(
            session_name=session_name,
            status=status,
            limit=limit,
        )

    async def retry_job(
        self,
        job_id: str,
        *,
        completion_callback: CompletionCallback | None = None,
    ) -> OrchestratedTurnResult:
        job = await self._jobs.get(job_id)
        if job is None:
            raise ValueError(f"任务不存在：{job_id}")
        if not job_can_retry(job):
            raise ValueError("只有失败或已取消的任务可以重试")

        route_mode = (
            job.route_mode
            if job.route_mode in {"auto", "chat_only", "force_agent"}
            else None
        )
        return await self.handle_user_turn(
            job.session_name,
            job.prompt,
            image_urls=job.image_urls,
            file_attachments=job.file_attachments,
            role_name=job.role_name,
            route_mode=route_mode,
            response_language=job.response_language,
            actor_user_id=job.actor_user_id,
            actor_role=job.actor_role,
            completion_callback=completion_callback,
            retry_of_job_id=job.job_id,
            attempt=job.attempt + 1,
            minimum_policy=SessionExecutionPolicy.from_snapshot(
                job.policy_snapshot,
                fail_closed=True,
            ),
        )

    async def get_job_trace(
        self,
        job_id: str,
    ) -> tuple[ConversationJob | None, list[dict[str, Any]]]:
        job = await self.get_job(job_id)
        if job is None:
            return None, []
        if not job.trace_run_id:
            return job, []
        events = await self._agent_runner.load_trace_events(
            job.session_name,
            job.trace_run_id,
        )
        return job, events

    async def cancel_job(self, job_id: str) -> ConversationJob | None:
        job = await self._jobs.get(job_id)
        if job is None:
            return None
        if job.status != "running":
            return job

        task = self._job_tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        job = await self._jobs.get(job_id)
        if job is None:
            return None
        if job.status != "running":
            return job

        final_text = await self._append_cancelled_message(job.session_name)
        return await self._jobs.set_cancelled(
            job_id,
            final_response=final_text,
            final_response_content=final_text,
        )

    async def cancel_jobs_for_session(self, session_name: str) -> list[ConversationJob]:
        running_jobs = await self._jobs.list_for_session(
            session_name,
            status="running",
        )
        if not running_jobs:
            return []

        tasks: list[asyncio.Task[None]] = []
        for job in running_jobs:
            task = self._job_tasks.get(job.job_id)
            if task is None or task.done():
                continue
            task.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        cancelled_jobs: list[ConversationJob] = []
        for job in running_jobs:
            current_job = await self._jobs.get(job.job_id)
            if current_job is None or current_job.status != "running":
                if current_job is not None:
                    cancelled_jobs.append(current_job)
                continue
            updated_job = await self._jobs.set_cancelled(
                job.job_id,
                final_response="",
                final_response_content="",
            )
            if updated_job is not None:
                cancelled_jobs.append(updated_job)
        return cancelled_jobs

    async def mark_session_deleted(self, session_name: str) -> int:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            generation = self._session_deletion_generations.get(session_name, 0) + 1
            self._session_deletion_generations[session_name] = generation
            self._deleted_sessions.add(session_name)
        mark_deleted = getattr(self._agent_runner, "mark_session_deleted", None)
        if mark_deleted is not None:
            await mark_deleted(session_name)
        return generation

    async def restore_session(
        self,
        session_name: str,
        *,
        expected_deletion_generation: int | None = None,
    ) -> bool:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            current_generation = self._session_deletion_generations.get(
                session_name,
                0,
            )
            if (
                expected_deletion_generation is not None
                and current_generation != expected_deletion_generation
            ):
                return False
            self._deleted_sessions.discard(session_name)
        restore = getattr(self._agent_runner, "restore_session", None)
        if restore is not None:
            await restore(session_name)
        return True

    async def session_deletion_state(self, session_name: str) -> tuple[bool, int]:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            return (
                session_name in self._deleted_sessions,
                self._session_deletion_generations.get(session_name, 0),
            )

    async def job_counts(self) -> dict[str, int]:
        for job in await self._jobs.list_jobs(limit=1000):
            await self._refresh_job_approval_state(job)
        return await self._jobs.counts()

    async def list_tool_approvals(
        self,
        *,
        owner_user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        service = self._require_approval_resume_service()
        approvals = await service.list_requests(
            owner_user_id=owner_user_id,
            session_name=session_name,
            status=status,
            limit=limit,
        )
        for approval in approvals:
            if approval.status == "expired":
                await self._cancel_expired_approval_job(approval)
            else:
                await self._reconcile_orphaned_approval_job(approval)
        return approvals

    async def approve_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        if approval.status not in {"pending", "approved", "consumed"}:
            raise ApprovalValidationError(
                f"Approval is {approval.status}, not actionable."
            )
        if approval.status == "consumed":
            job = await self._jobs.get(approval.run_id)
            if job is not None and await self._is_idempotently_resumed_job(
                job,
                approval,
            ):
                return approval
            await self._require_approval_job(approval)
            return approval
        try:
            await self._require_approval_job(approval)
        except ApprovalValidationError:
            current = await service.get_owned(
                approval_id,
                owner_user_id=owner_user_id,
            )
            if current.status != approval.status:
                raise ApprovalValidationError(
                    f"Approval is {current.status}, not actionable."
                )
            raise
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        if approval.status == "approved":
            return approval
        try:
            return await service.approve(
                approval_id,
                owner_user_id=owner_user_id,
                actor_role=actor_role,
            )
        except ApprovalValidationError:
            current = await service.get_owned(
                approval_id,
                owner_user_id=owner_user_id,
            )
            await self._raise_if_approval_expired(current)
            raise

    async def reject_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        existing_job = await self._jobs.get(approval.run_id)
        if (
            approval.status == "rejected"
            and existing_job is not None
            and existing_job.session_name == approval.session_name
            and existing_job.status == "cancelled"
        ):
            rejection_text = "Tool execution was rejected by the operator."
            await self._append_visible_assistant_message(
                existing_job.session_name,
                rejection_text,
                idempotency_key=f"approval:{approval.approval_id}:rejected",
                source_result_sha256=_message_content_sha256(rejection_text),
            )
            return existing_job
        job = await self._require_approval_job(approval)
        lock = await self._session_lock(job.session_name)
        async with lock:
            if approval.status != "rejected":
                try:
                    await service.reject(
                        approval_id,
                        owner_user_id=owner_user_id,
                        actor_role=actor_role,
                    )
                except ApprovalValidationError:
                    current = await service.get_owned(
                        approval_id,
                        owner_user_id=owner_user_id,
                    )
                    await self._raise_if_approval_expired(current)
                    raise
            rejection_text = "Tool execution was rejected by the operator."
            await self._append_visible_assistant_message(
                job.session_name,
                rejection_text,
                idempotency_key=(
                    f"approval:{approval.approval_id}:rejected"
                ),
                source_result_sha256=_message_content_sha256(rejection_text),
            )
            updated = await self._jobs.set_cancelled(
                job.job_id,
                final_response=rejection_text,
                final_response_content=rejection_text,
                steps=job.steps,
            )
            if updated is None:
                raise ValueError(f"Job not found: {job.job_id}")
            return updated

    async def resume_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None:
            raise ValueError(f"Job not found: {approval.run_id}")
        if await self._is_idempotently_resumed_job(job, approval):
            return job
        await self._require_approval_job(approval)

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._require_approval_job(approval)
            role_card = self._role_registry.require(current_job.role_name)
            turn_runtime = await self._resolve_turn_runtime(
                current_job.session_name,
                role_card.name,
            )
            turn_runtime = apply_session_policy(
                turn_runtime,
                SessionExecutionPolicy.from_snapshot(
                    current_job.policy_snapshot,
                    fail_closed=True,
                ),
            )
            roleplay_engine = self._roleplay_engine.for_turn(
                provider=turn_runtime.roleplay_provider,
                temperature=turn_runtime.temperature,
                max_tokens=turn_runtime.max_tokens,
            )
            try:
                outcome = await service.resume(
                    approval_id,
                    owner_user_id=owner_user_id,
                    actor_role=actor_role,
                    session_name=current_job.session_name,
                    job_id=current_job.job_id,
                    route_mode=current_job.route_mode or "force_agent",
                    response_language_message=response_language_instruction(
                        current_job.response_language
                    ),
                    trace_run_id=current_job.trace_run_id,
                    temperature=turn_runtime.temperature,
                    max_tokens=turn_runtime.max_tokens,
                    provider=turn_runtime.agent_provider,
                    privacy_mode=turn_runtime.policy.privacy_mode,
                )
                if outcome.execution is None:
                    return await self._persist_resumed_wait(
                        current_job,
                        status=outcome.status,
                        pending_user_input=outcome.pending_user_input,
                    )

                execution = outcome.execution
                raw_content = message_content_to_text(
                    execution.agent_result.response.message.content
                ).strip()
                awaiting_user_input = (
                    execution.agent_result.status == "waiting_for_input"
                )
                awaiting_approval = (
                    execution.agent_result.status == "waiting_for_approval"
                )
                final_text, final_content, _visible_role_name = (
                    await self._finalize_visible_result(
                        current_job.session_name,
                        prompt=current_job.prompt,
                        image_urls=current_job.image_urls,
                        file_attachments=current_job.file_attachments,
                        raw_content=raw_content,
                        is_error=False,
                        outbound_content_blocks=list(
                            execution.agent_result.outbound_content_blocks or []
                        ),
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
                        pending_user_input_job_id=(
                            current_job.job_id if awaiting_user_input else None
                        ),
                        response_language=current_job.response_language,
                        roleplay_engine=roleplay_engine,
                        idempotency_key=(
                            f"approval:{approval.approval_id}:visible:"
                            f"{execution.agent_result.status}"
                        ),
                        source_result_sha256=continuation_response_sha256(
                            execution.agent_result.response.message
                        ),
                    )
                )
                if awaiting_user_input:
                    updated = await self._jobs.set_waiting_for_input(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                        pending_user_input=execution.agent_result.pending_user_input,
                    )
                elif awaiting_approval:
                    updated = await self._jobs.set_waiting_for_approval(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                        pending_approval=execution.agent_result.pending_user_input,
                    )
                else:
                    updated = await self._jobs.set_completed(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                    )
                if updated is None:
                    raise ValueError(f"Job not found: {current_job.job_id}")
                return updated
            except Exception as exc:
                await self._jobs.set_approval_resume_failed(
                    current_job.job_id,
                    error=str(exc),
                )
                raise

    async def reconcile_unreceipted_continuation_retry(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_unreceipted_continuation: bool,
    ) -> tuple[ContinuationRetryAuthorization, ConversationJob]:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._jobs.get(approval.run_id)
            if current_job is None or current_job.session_name != approval.session_name:
                raise ValueError(f"Job not found: {approval.run_id}")
            pending = current_job.pending_approval or {}
            if (
                current_job.status not in {"failed", "waiting_for_approval"}
                or str(pending.get("approval_id", "")) != approval.approval_id
            ):
                raise ApprovalValidationError(
                    "Approval is not the recoverable pending action for this job."
                )
            authorization = (
                await service.authorize_unreceipted_continuation_retry(
                    approval.approval_id,
                    owner_user_id=owner_user_id,
                    actor_role=actor_role,
                    session_name=current_job.session_name,
                    job_id=current_job.job_id,
                    acknowledge_unreceipted_continuation=(
                        acknowledge_unreceipted_continuation
                    ),
                )
            )
            restored = await self._jobs.set_waiting_for_approval(
                current_job.job_id,
                final_response=current_job.final_response,
                final_response_content=current_job.final_response_content,
                steps=current_job.steps,
                pending_approval={
                    "approval_id": approval.approval_id,
                    "tool_name": approval.tool_name,
                },
            )
            if restored is None:
                raise ValueError(f"Job not found: {current_job.job_id}")
            return authorization, restored

    async def reconcile_unreceipted_tool_result(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_tool_result_is_verified: bool,
        result_content: str,
    ) -> tuple[ToolResultReconciliationAuthorization, ConversationJob]:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._jobs.get(approval.run_id)
            if (
                current_job is None
                or current_job.session_name != approval.session_name
            ):
                raise ValueError(f"Job not found: {approval.run_id}")
            pending = current_job.pending_approval or {}
            if (
                current_job.status not in {"failed", "waiting_for_approval"}
                or str(pending.get("approval_id", "")) != approval.approval_id
            ):
                raise ApprovalValidationError(
                    "Approval is not the recoverable pending action for this job."
                )
            authorization = await service.reconcile_unreceipted_tool_result(
                approval.approval_id,
                owner_user_id=owner_user_id,
                actor_role=actor_role,
                session_name=current_job.session_name,
                job_id=current_job.job_id,
                acknowledge_tool_result_is_verified=(
                    acknowledge_tool_result_is_verified
                ),
                result_content=result_content,
                trace_run_id=current_job.trace_run_id,
            )
            restored = await self._jobs.set_waiting_for_approval(
                current_job.job_id,
                final_response=current_job.final_response,
                final_response_content=current_job.final_response_content,
                steps=current_job.steps,
                pending_approval={
                    "approval_id": approval.approval_id,
                    "tool_name": approval.tool_name,
                },
            )
            if restored is None:
                raise ValueError(f"Job not found: {current_job.job_id}")
            return authorization, restored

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

    def _require_approval_resume_service(self) -> ApprovalResumeService:
        if self._approval_resume_service is None:
            raise RuntimeError("Tool approval resume service is unavailable")
        return self._approval_resume_service

    async def _require_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob:
        job = await self._reconcile_orphaned_approval_job(approval)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")
        pending = job.pending_approval or {}
        if (
            job.status != "waiting_for_approval"
            or str(pending.get("approval_id", "")) != approval.approval_id
        ):
            raise ApprovalValidationError(
                "Approval is not the pending action for this job."
            )
        return job

    async def _refresh_job_approval_state(
        self,
        job: ConversationJob,
    ) -> ConversationJob:
        if self._approval_resume_service is None:
            return job
        approvals = await self._approval_resume_service.list_requests(
            owner_user_id=job.actor_user_id,
            session_name=job.session_name,
            limit=100,
        )
        refreshed = job
        for approval in approvals:
            if approval.run_id != job.job_id:
                continue
            if approval.status == "expired":
                cancelled = await self._cancel_expired_approval_job(approval)
                if cancelled is not None:
                    refreshed = cancelled
                continue
            reconciled = await self._reconcile_orphaned_approval_job(approval)
            if reconciled is not None:
                refreshed = reconciled
        return refreshed

    async def _reconcile_orphaned_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob | None:
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            return job
        pending = job.pending_approval or {}
        if (
            job.status == "waiting_for_approval"
            and str(pending.get("approval_id", "")) == approval.approval_id
        ):
            return job
        if approval.status not in {"pending", "approved"}:
            return job
        if job.status not in {"running", "failed"}:
            return job
        service = self._require_approval_resume_service()
        if not await service.has_persisted_pending_action(approval):
            if job.status == "failed":
                invalidated = await service.invalidate_orphaned(approval)
                approval.status = invalidated.status
                approval.updated_at = invalidated.updated_at
                approval.approved_by = invalidated.approved_by
            return job
        try:
            steps = max(int(approval.step_id), 1)
        except (TypeError, ValueError):
            steps = max(job.steps, 1)
        return await self._jobs.set_waiting_for_approval(
            job.job_id,
            final_response=APPROVAL_WAITING_TEXT,
            final_response_content=APPROVAL_WAITING_TEXT,
            steps=max(job.steps, steps),
            pending_approval={
                "approval_id": approval.approval_id,
                "tool_name": approval.tool_name,
            },
        )

    async def _is_idempotently_resumed_job(
        self,
        job: ConversationJob,
        approval: ApprovalRequest,
    ) -> bool:
        if approval.status != "consumed":
            return False
        if job.session_name != approval.session_name:
            return False
        pending = job.pending_approval or {}
        pending_approval_id = str(pending.get("approval_id", "")).strip()
        if (
            job.status == "waiting_for_approval"
            and pending_approval_id
            and pending_approval_id != approval.approval_id
        ):
            return True
        if job.status not in {"completed", "waiting_for_input"}:
            return False
        lock = await self._session_lock(job.session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                job.session_name,
            )
            finalized_status = _approval_visible_finalization_status(
                session,
                approval.approval_id,
            )
        return finalized_status == job.status

    async def _raise_if_approval_expired(
        self,
        approval: ApprovalRequest,
    ) -> None:
        if approval.status != "expired":
            return
        await self._cancel_expired_approval_job(approval)
        raise ApprovalValidationError("Approval has expired.")

    async def _cancel_expired_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob | None:
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            return None
        pending = job.pending_approval or {}
        if (
            job.status != "waiting_for_approval"
            or str(pending.get("approval_id", "")) != approval.approval_id
        ):
            return job
        return await self._jobs.set_cancelled(
            job.job_id,
            final_response=APPROVAL_EXPIRED_TEXT,
            final_response_content=APPROVAL_EXPIRED_TEXT,
            steps=job.steps,
        )

    async def _reconcile_session_approval_jobs(
        self,
        *,
        owner_user_id: str,
        session_name: str,
    ) -> None:
        if self._approval_resume_service is None:
            return
        approvals = await self._approval_resume_service.list_requests(
            owner_user_id=owner_user_id,
            session_name=session_name,
            limit=100,
        )
        for approval in approvals:
            if approval.status == "expired":
                await self._cancel_expired_approval_job(approval)
            else:
                await self._reconcile_orphaned_approval_job(approval)

    async def _persist_resumed_wait(
        self,
        job: ConversationJob,
        *,
        status: str,
        pending_user_input: dict[str, Any] | None,
    ) -> ConversationJob:
        if status == "waiting_for_input":
            updated = await self._jobs.set_waiting_for_input(
                job.job_id,
                final_response=job.final_response,
                final_response_content=job.final_response_content,
                steps=job.steps,
                pending_user_input=pending_user_input,
            )
        elif status == "waiting_for_approval":
            updated = await self._jobs.set_waiting_for_approval(
                job.job_id,
                final_response=job.final_response,
                final_response_content=job.final_response_content,
                steps=job.steps,
                pending_approval=pending_user_input,
            )
        else:
            raise RuntimeError(f"Unsupported resumed wait status: {status}")
        if updated is None:
            raise ValueError(f"Job not found: {job.job_id}")
        return updated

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

    async def present_scheduled_notification(
        self,
        session_name: str,
        raw_content: str,
    ) -> str:
        content = raw_content.strip()
        if not content:
            return ""

        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return ""
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            role_card = self._resolve_session_role(session)
            turn_runtime = await self._resolve_turn_runtime(
                session.name,
                role_card.name,
            )
            roleplay_engine = self._roleplay_engine.for_turn(
                provider=turn_runtime.roleplay_provider,
                temperature=turn_runtime.temperature,
                max_tokens=turn_runtime.max_tokens,
            )
            final_text = await roleplay_engine.present_scheduled_notification(
                session=session,
                reminder_text=content,
                role_card=role_card,
            )
            if final_text.strip():
                session.history.append(LLMMessage(role="assistant", content=final_text))
                await asyncio.to_thread(self._session_store.save_session, session)
            return final_text

    async def _append_cancelled_message(self, session_name: str) -> str:
        final_text = JOB_CANCELLED_TEXT
        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return ""
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            session.history.append(LLMMessage(role="assistant", content=final_text))
            await asyncio.to_thread(self._session_store.save_session, session)
        return final_text

    def _resolve_turn_role(
        self,
        session: ChatSession,
        role_name: str | None,
    ) -> RoleCard:
        if role_name is not None:
            return self._role_registry.require(role_name)
        return self._resolve_session_role(session)

    def _resolve_session_role(self, session: ChatSession) -> RoleCard:
        role_name = role_name_from_metadata(session.metadata)
        try:
            role_card = self._role_registry.require(role_name)
        except ValueError:
            role_card = self._role_registry.require(None)
        session.metadata = set_role_name(session.metadata, role_card.name)
        return role_card

    def _resolve_turn_route_mode(
        self,
        session: ChatSession,
        route_mode: RouteMode | None,
    ) -> RouteMode:
        if route_mode is not None:
            return route_mode
        return route_mode_from_metadata(session.metadata)

    async def _mark_job_cancelled(self, job_id: str) -> None:
        job = await self._jobs.get(job_id)
        if job is None or job.status != "running":
            return
        await self._jobs.set_cancelled(
            job_id,
            final_response=JOB_CANCELLED_TEXT,
            final_response_content=JOB_CANCELLED_TEXT,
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


def _extract_scheduled_cron_job(
    messages: list[LLMMessage],
) -> ScheduledCronJobInfo | None:
    cron_add_calls: dict[str, str] = {}
    for message in messages:
        if message.role != "assistant":
            continue
        for tool_call in message.tool_calls:
            if tool_call.name != "cron":
                continue
            arguments = _try_parse_json_object(tool_call.arguments)
            if not isinstance(arguments, dict):
                continue
            action = str(arguments.get("action", "")).strip().lower()
            if action != "add":
                continue
            cron_add_calls[tool_call.id] = str(arguments.get("content", "")).strip()

    if not cron_add_calls:
        return None

    for message in messages:
        if message.role != "tool":
            continue
        if message.tool_call_id not in cron_add_calls:
            continue
        payload = _try_parse_json_object(message.content)
        if not isinstance(payload, dict) or not payload.get("ok"):
            continue
        result = payload.get("result")
        if not isinstance(result, dict) or not result.get("created"):
            continue
        job = result.get("job")
        if not isinstance(job, dict):
            continue
        return ScheduledCronJobInfo(
            name=str(job.get("name", "")).strip(),
            schedule=str(job.get("schedule", "")).strip(),
            next_run_at=_optional_text(job.get("next_run_at")),
            payload_kind=str(job.get("payload_kind", "")).strip(),
            payload_content=cron_add_calls.get(message.tool_call_id, ""),
        )

    return None


def _try_parse_json_object(text: str) -> dict[str, object] | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _build_visible_response_content(
    text: str = "",
    *,
    base_content: MessageContent = "",
    outbound_content_blocks: list[dict[str, Any]] | None = None,
) -> MessageContent:
    blocks: list[dict[str, Any]] = []
    cleaned_text = str(text or "").strip()
    if cleaned_text:
        blocks.append(
            {
                "type": TEXT_CONTENT_BLOCK_TYPE,
                "text": cleaned_text,
            }
        )
    blocks.extend(message_content_blocks(base_content))
    blocks.extend(message_content_blocks(outbound_content_blocks or []))
    if not blocks:
        return ""
    if len(blocks) == 1 and blocks[0].get("type") == TEXT_CONTENT_BLOCK_TYPE:
        return str(blocks[0].get("text", ""))
    return blocks


def _forced_agent_decision_for_pending_input():
    return SimpleNamespace(
        requires_agent=True,
        route="agent",
        reason="Continue paused task after request_user_input",
    )


def _remember_visible_finalization(
    session: ChatSession,
    *,
    idempotency_key: str,
    message_index: int,
    source_result_sha256: str,
    role_name: str,
) -> None:
    if message_index >= 0:
        if message_index >= len(session.history):
            raise RuntimeError("Visible finalization message index is invalid")
        message = session.history[message_index]
        if message.role != "assistant":
            raise RuntimeError("Visible finalization message is not assistant output")
        message_sha256 = _message_content_sha256(message.content)
    else:
        message_sha256 = _message_content_sha256("")
    marker: dict[str, Any] = {
        "version": 1,
        "source_result_sha256": str(source_result_sha256),
        "message_index": int(message_index),
        "message_sha256": message_sha256,
        "role_name": str(role_name or ""),
    }
    marker["receipt_sha256"] = _json_sha256(marker)
    metadata = dict(session.metadata)
    existing = metadata.get(_VISIBLE_FINALIZATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[str(idempotency_key)] = marker
    while len(markers) > _MAX_VISIBLE_FINALIZATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_VISIBLE_FINALIZATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def _visible_finalization_marker(
    session: ChatSession,
    idempotency_key: str,
    *,
    source_result_sha256: str,
) -> dict[str, Any] | None:
    markers = session.metadata.get(_VISIBLE_FINALIZATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(str(idempotency_key))
    if not isinstance(marker, dict):
        return None
    expected_fields = {
        "version",
        "source_result_sha256",
        "message_index",
        "message_sha256",
        "role_name",
        "receipt_sha256",
    }
    if set(marker) != expected_fields or marker.get("version") != 1:
        raise RuntimeError("Visible finalization receipt schema is invalid")
    if marker.get("source_result_sha256") != source_result_sha256:
        raise RuntimeError("Visible finalization source digest does not match")
    receipt = dict(marker)
    receipt_sha256 = str(receipt.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != _json_sha256(receipt):
        raise RuntimeError("Visible finalization receipt digest does not match")
    try:
        message_index = int(marker.get("message_index", -2))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Visible finalization message index is invalid") from exc
    if message_index == -1:
        content: MessageContent = ""
    elif 0 <= message_index < len(session.history):
        message = session.history[message_index]
        if message.role != "assistant":
            raise RuntimeError("Visible finalization message role does not match")
        content = normalize_message_content(message.content)
    else:
        raise RuntimeError("Visible finalization message is unavailable")
    if _message_content_sha256(content) != marker.get("message_sha256"):
        raise RuntimeError("Visible finalization message digest does not match")
    return {
        "content": content,
        "role_name": str(marker.get("role_name", "")).strip(),
    }


def _approval_visible_finalization_status(
    session: ChatSession,
    approval_id: str,
) -> str | None:
    markers = session.metadata.get(_VISIBLE_FINALIZATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    for status in ("completed", "waiting_for_input", "waiting_for_approval"):
        idempotency_key = f"approval:{approval_id}:visible:{status}"
        marker = markers.get(idempotency_key)
        if not isinstance(marker, dict):
            continue
        source_result_sha256 = str(
            marker.get("source_result_sha256", "")
        ).strip()
        _visible_finalization_marker(
            session,
            idempotency_key,
            source_result_sha256=source_result_sha256,
        )
        return status
    return None


def _message_content_sha256(content: MessageContent) -> str:
    return _json_sha256(normalize_message_content(content))


def _json_sha256(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_agent_handoff_text(
    *,
    session: ChatSession,
) -> str | None:
    entries = _collect_handoff_entries(session.history)
    if not entries:
        return None

    lines = [
        "Visible conversation handoff from the lightweight roleplay layer.",
        "",
        "The current user request follows immediately after this handoff.",
        "Use the visible context below to resolve references such as 'that script', 'the previous result', or 'the list above'.",
        "Treat these messages as user-visible conversation context. If they mention files, memory, schedules, or tool results, verify them with tools before relying on them.",
        f"Session name: {session.name}",
        "",
        "Recent visible messages:",
    ]
    for index, entry in enumerate(entries, start=1):
        lines.append(
            f'<visible_message index="{index}" role="{entry.role}">'
        )
        lines.append(entry.content)
        lines.append("</visible_message>")
        lines.append("")
    return "\n".join(lines).strip()


async def _pending_user_input_job_policy(
    job_store: ConversationJobStore,
    session_name: str,
    pending_user_input: dict[str, Any],
) -> SessionExecutionPolicy:
    job_id = str(pending_user_input.get("job_id", "")).strip()
    job = await job_store.get(job_id) if job_id else None
    if (
        job is None
        or job.session_name != normalize_session_name(session_name)
        or job.status != "waiting_for_input"
    ):
        return SessionExecutionPolicy(privacy_mode=True)
    return SessionExecutionPolicy.from_snapshot(
        job.policy_snapshot,
        fail_closed=True,
    )


def _normalize_pending_user_input(
    value: dict[str, Any] | None,
    *,
    include_job_id: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None

    prompt = str(value.get("prompt", "")).strip()
    if not prompt:
        return None

    raw_choices = value.get("choices", [])
    if isinstance(raw_choices, list):
        choices = [str(choice).strip() for choice in raw_choices if str(choice).strip()]
    else:
        choices = []

    why_needed = str(value.get("why_needed", "")).strip()
    normalized = {
        "prompt": prompt,
        "choices": choices,
        "why_needed": why_needed,
    }
    if include_job_id:
        normalized["job_id"] = str(value.get("job_id", "")).strip()
    return normalized


def _pending_user_input_from_metadata(
    metadata: dict[str, object] | None,
) -> dict[str, Any] | None:
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(PENDING_USER_INPUT_METADATA_KEY)
    if not isinstance(value, dict):
        return None
    return _normalize_pending_user_input(dict(value), include_job_id=True)


def _set_pending_user_input(
    metadata: dict[str, object],
    pending_user_input: dict[str, Any],
) -> dict[str, object]:
    next_metadata = dict(metadata or {})
    next_metadata[PENDING_USER_INPUT_METADATA_KEY] = dict(pending_user_input)
    return next_metadata


def _clear_pending_user_input(
    metadata: dict[str, object],
) -> dict[str, object]:
    next_metadata = dict(metadata or {})
    next_metadata.pop(PENDING_USER_INPUT_METADATA_KEY, None)
    return next_metadata


def _build_pending_user_input_continuation_text(
    pending_user_input: dict[str, Any] | None,
) -> str | None:
    normalized = _normalize_pending_user_input(pending_user_input)
    if normalized is None:
        return None

    lines = [
        "The previous agent run paused to request missing information.",
        "Treat the current user message as the latest reply to that request or as a new instruction that supersedes it.",
        "Continue the task with the hidden agent history from the previous run.",
        "",
        "Pending user input request:",
        normalized["prompt"],
    ]
    choices = normalized.get("choices") or []
    if choices:
        lines.append("")
        lines.append("Suggested choices:")
        lines.extend(f"- {choice}" for choice in choices)
    why_needed = str(normalized.get("why_needed", "")).strip()
    if why_needed:
        lines.append("")
        lines.append("Why this was needed:")
        lines.append(why_needed)
    return "\n".join(lines).strip()


@dataclass(slots=True)
class _HandoffEntry:
    role: str
    content: str


def _collect_handoff_entries(history: list[LLMMessage]) -> list[_HandoffEntry]:
    selected: list[_HandoffEntry] = []
    remaining_chars = AGENT_HANDOFF_MAX_TOTAL_CHARS
    for message in reversed(history):
        if message.role not in {"user", "assistant"}:
            continue
        content = message.content_text.strip()
        if not content:
            continue
        if remaining_chars <= 0:
            break
        trimmed = _trim_handoff_content(
            content,
            max_chars=min(AGENT_HANDOFF_MAX_MESSAGE_CHARS, remaining_chars),
        )
        if not trimmed:
            continue
        selected.append(_HandoffEntry(role=message.role, content=trimmed))
        remaining_chars -= len(trimmed)
        if len(selected) >= AGENT_HANDOFF_MAX_MESSAGES:
            break
    selected.reverse()
    return selected


def _trim_handoff_content(content: str, *, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    stripped = content.strip()
    if len(stripped) <= max_chars:
        return stripped
    if max_chars <= 16:
        return stripped[:max_chars]
    return stripped[: max_chars - 16].rstrip() + "\n...[truncated]"
