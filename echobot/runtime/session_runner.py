from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Sequence
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..agent import AgentCore, AgentRunResult, TraceCallback
from ..models import (
    FileInput,
    ImageInput,
    LLMMessage,
    LLMResponse,
    ToolCall,
    message_content_to_text,
)
from ..memory import MemoryScopeContext, bind_memory_scope
from ..naming import normalize_name_token
from ..skill_support import SkillRegistry
from ..tools import (
    ApprovalRequest,
    ToolExecutionContext,
    ToolRegistry,
    ToolResult,
)
from ..tools.approvals import tool_arguments_sha256
from .agent_traces import AgentTraceStore
from .sessions import ChatSession, SessionStore
from .turns import run_agent_turn


ToolRegistryFactory = Callable[[str, bool], ToolRegistry | None]
_APPROVAL_CONTINUATIONS_METADATA_KEY = "approval_continuations"
_APPROVED_TOOL_DISPATCHES_METADATA_KEY = "approved_tool_dispatches"
_MANUAL_RECONCILIATIONS_METADATA_KEY = "manual_approved_tool_reconciliations"
_MAX_APPROVAL_CONTINUATION_MARKERS = 100
_MAX_APPROVED_TOOL_DISPATCH_MARKERS = 100
_MAX_MANUAL_RECONCILIATION_MARKERS = 100
_MAX_RECONCILED_RESULT_BYTES = 16 * 1024


@dataclass(slots=True)
class SessionRunResult:
    session: ChatSession
    agent_result: AgentRunResult
    trace_run_id: str | None = None


@dataclass(slots=True)
class ApprovedToolDispatch:
    session: ChatSession
    continued_messages: list[LLMMessage]
    outbound_content_blocks: list[dict[str, Any]]
    step: int
    tool_call_id: str
    result_sha256: str
    status: str = "completed"
    pending_user_input: dict[str, Any] = field(default_factory=dict)


class SessionAgentRunner:
    def __init__(
        self,
        agent: AgentCore,
        session_store: SessionStore,
        *,
        skill_registry: SkillRegistry | None = None,
        tool_registry_factory: ToolRegistryFactory | None = None,
        default_temperature: float | None = None,
        default_max_tokens: int | None = None,
        default_max_steps: int = 50,
        trace_store: AgentTraceStore | None = None,
    ) -> None:
        self._agent = agent
        self._session_store = session_store
        self._skill_registry = skill_registry
        self._tool_registry_factory = tool_registry_factory
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._default_max_steps = max(int(default_max_steps), 1)
        self._trace_store = trace_store
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        self._deleted_sessions: set[str] = set()
        self._deleted_sessions_guard = asyncio.Lock()

    def set_provider(self, provider) -> None:
        self._agent.provider = provider

    def set_generation_defaults(
        self,
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> None:
        self._default_temperature = temperature
        self._default_max_tokens = max_tokens

    async def load_session(self, session_name: str) -> ChatSession:
        lock = await self._session_lock(session_name)
        async with lock:
            return await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )

    async def mark_session_deleted(self, session_name: str) -> None:
        async with self._deleted_sessions_guard:
            self._deleted_sessions.add(session_name)

    async def restore_session(self, session_name: str) -> None:
        async with self._deleted_sessions_guard:
            self._deleted_sessions.discard(session_name)

    async def run_prompt(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls: Sequence[ImageInput] | None = None,
        file_attachments: Sequence[FileInput] | None = None,
        scheduled_context: bool = False,
        extra_system_messages: Sequence[str] | None = None,
        transient_system_messages: Sequence[str] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_run_id: str | None = None,
        execution_context: ToolExecutionContext | None = None,
        provider=None,
    ) -> SessionRunResult:
        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                raise RuntimeError(f"Session is deleted: {session_name}")
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            tool_registry = None
            if self._tool_registry_factory is not None:
                tool_registry = await asyncio.to_thread(
                    self._tool_registry_factory,
                    session.name,
                    scheduled_context,
                )
                if tool_registry is not None and execution_context is not None:
                    tool_registry = tool_registry.with_execution_context(
                        execution_context
                    )

            trace_callback, active_trace_run_id = self._build_trace_callback(
                session.name,
                trace_run_id=trace_run_id,
            )
            if trace_callback is not None:
                await trace_callback(
                    "turn_started",
                    {
                        "prompt": prompt,
                        "image_count": len(image_urls or []),
                        "file_count": len(file_attachments or []),
                        "scheduled_context": scheduled_context,
                        "history_length": len(session.history),
                        "tool_names": tool_registry.names() if tool_registry is not None else [],
                        "extra_system_messages_count": len(extra_system_messages or []),
                        "transient_system_messages_count": len(
                            transient_system_messages or []
                        ),
                    },
                )

            try:
                turn_agent = self._agent
                if provider is not None:
                    turn_agent = AgentCore(
                        provider,
                        system_prompt=self._agent.system_prompt,
                        memory_support=self._agent.memory_support,
                    )
                memory_scope = _memory_scope_context(
                    session,
                    execution_context=execution_context,
                    memory_support=turn_agent.memory_support,
                )
                with bind_memory_scope(memory_scope):
                    result = await run_agent_turn(
                        turn_agent,
                        prompt,
                        list(session.history),
                        image_urls=image_urls,
                        file_attachments=file_attachments,
                        compressed_summary=session.compressed_summary,
                        skill_registry=self._skill_registry,
                        tool_registry=tool_registry,
                        extra_system_messages=extra_system_messages,
                        transient_system_messages=transient_system_messages,
                        temperature=(
                            self._default_temperature
                            if temperature is None
                            else temperature
                        ),
                        max_tokens=(
                            self._default_max_tokens
                            if max_tokens is None
                            else max_tokens
                        ),
                        max_steps=self._default_max_steps,
                        trace_callback=trace_callback,
                    )
                session.history = list(result.history)
                session.compressed_summary = result.compressed_summary
                deleted = await self._is_session_deleted(session.name)
                if not deleted:
                    await asyncio.to_thread(self._session_store.save_session, session)
            except Exception as exc:
                if trace_callback is not None:
                    await trace_callback(
                        "turn_failed",
                        {
                            "error": str(exc),
                            "error_type": type(exc).__name__,
                        },
                    )
                raise

            if trace_callback is not None:
                await trace_callback(
                    "turn_completed",
                    {
                        "steps": result.steps,
                        "status": result.status,
                        "history_length": len(session.history),
                        "final_message": _message_to_trace_dict(result.response.message),
                        "usage": result.response.usage.to_dict(),
                        "compressed_summary": session.compressed_summary,
                        "pending_user_input": result.pending_user_input,
                    },
                )
            return SessionRunResult(
                session=session,
                agent_result=result,
                trace_run_id=active_trace_run_id,
            )

    async def append_assistant_message(
        self,
        session_name: str,
        content: str,
    ) -> ChatSession:
        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return ChatSession(
                    name=session_name,
                    history=[],
                    updated_at="",
                )
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            session.history.append(LLMMessage(role="assistant", content=content))
            deleted = await self._is_session_deleted(session.name)
            if not deleted:
                await asyncio.to_thread(self._session_store.save_session, session)
            return session

    async def execute_approved_tool(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
        execution_context: ToolExecutionContext,
        trace_run_id: str | None = None,
    ) -> ApprovedToolDispatch:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            tool_registry, _extra_system_messages = await self._resume_tool_registry(
                session,
                execution_context=execution_context,
            )
            (
                approval_message_index,
                tool_call,
                sibling_tool_calls,
            ) = _find_pending_approval_tool_call(
                session.history,
                approval,
            )
            approved_context = execution_context.with_step(
                approval.step_id
            ).with_approval(approval.approval_id)
            result = await tool_registry.with_execution_context(
                approved_context
            ).execute(tool_call)
            if result.is_error or result.control is not None:
                raise RuntimeError(
                    f"Approved tool execution failed: {result.content}"
                )

            continued_messages = self._agent.continuation_messages_for_tool_result(result)
            outbound_content_blocks = list(result.outbound_content_blocks)
            tool_result_contents = [result.content]
            control = None
            sibling_results = []
            sibling_registry = tool_registry.with_execution_context(
                execution_context.with_step(approval.step_id).with_approval("")
            )
            for sibling_call in sibling_tool_calls:
                sibling_result = await sibling_registry.execute(sibling_call)
                sibling_results.append(sibling_result)
                sibling_messages = self._agent.continuation_messages_for_tool_result(
                    sibling_result
                )
                continued_messages.extend(sibling_messages)
                outbound_content_blocks.extend(
                    sibling_result.outbound_content_blocks
                )
                tool_result_contents.append(sibling_result.content)
                if sibling_result.control is not None:
                    control = sibling_result.control
                    continued_messages.append(
                        LLMMessage(
                            role="assistant",
                            content=control.response_content,
                        )
                    )
                    break
            session.history = list(session.history[:approval_message_index])
            session.history.extend(continued_messages)
            dispatch = ApprovedToolDispatch(
                session=session,
                continued_messages=continued_messages,
                outbound_content_blocks=outbound_content_blocks,
                step=_approval_step_number(approval),
                tool_call_id=result.call_id,
                result_sha256=hashlib.sha256(
                    json.dumps(
                        tool_result_contents,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest(),
                status=(control.status if control is not None else "completed"),
                pending_user_input=(
                    dict(control.metadata or {}) if control is not None else {}
                ),
            )
            _remember_approved_tool_dispatch(
                session,
                approval=approval,
                dispatch=dispatch,
            )
            await asyncio.to_thread(self._session_store.save_session, session)

            trace_callback, _active_trace_run_id = self._build_trace_callback(
                session.name,
                trace_run_id=trace_run_id,
            )
            if trace_callback is not None:
                await trace_callback(
                    "tool_result",
                    {
                        "step": _approval_step_number(approval),
                        "tool_name": result.tool_name,
                        "tool_call_id": result.call_id,
                        "is_error": False,
                        "message": _message_to_trace_dict(continued_messages[0]),
                        "source": "approved_resume",
                    },
                )
                for trace_event in result.trace_events:
                    await trace_callback(
                        trace_event.event,
                        {
                            "step": _approval_step_number(approval),
                            "tool_name": result.tool_name,
                            "tool_call_id": result.call_id,
                            **trace_event.data,
                        },
                    )
                for sibling_result in sibling_results:
                    await trace_callback(
                        "tool_result",
                        {
                            "step": _approval_step_number(approval),
                            "tool_name": sibling_result.tool_name,
                            "tool_call_id": sibling_result.call_id,
                            "is_error": sibling_result.is_error,
                            "message": _message_to_trace_dict(
                                sibling_result.to_message()
                            ),
                            "source": "approved_resume_sibling",
                        },
                    )
                    for trace_event in sibling_result.trace_events:
                        await trace_callback(
                            trace_event.event,
                            {
                                "step": _approval_step_number(approval),
                                "tool_name": sibling_result.tool_name,
                                "tool_call_id": sibling_result.call_id,
                                **trace_event.data,
                            },
                        )

            return dispatch

    async def recover_checkpointed_approved_tool(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
    ) -> ApprovedToolDispatch | None:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            marker = _approved_tool_dispatch_marker(session, approval)
            if marker is None:
                return None
            return ApprovedToolDispatch(
                session=session,
                continued_messages=[],
                outbound_content_blocks=marker["outbound_content_blocks"],
                step=_approval_step_number(approval),
                tool_call_id=marker["tool_call_id"],
                result_sha256=marker["result_sha256"],
                status=marker["status"],
                pending_user_input=marker["pending_user_input"],
            )

    async def checkpoint_reconciled_approved_tool(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
        result_content: str,
        trace_run_id: str | None = None,
    ) -> ApprovedToolDispatch:
        """Checkpoint a manually verified result without executing anything."""

        _validate_reconciled_result_content(result_content)
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            (
                approval_message_index,
                tool_call,
                sibling_tool_calls,
            ) = _find_pending_approval_tool_call(
                session.history,
                approval,
            )

            approved_result = ToolResult(
                call_id=tool_call.id,
                tool_name=tool_call.name,
                content=result_content,
            )
            sibling_results = [
                ToolResult(
                    call_id=sibling_call.id,
                    tool_name=sibling_call.name,
                    content=_manual_reconciliation_sibling_error(sibling_call),
                    is_error=True,
                )
                for sibling_call in sibling_tool_calls
            ]
            all_results = [approved_result, *sibling_results]
            continued_messages = [
                result.to_message() for result in all_results
            ]
            tool_result_contents = [result.content for result in all_results]
            session.history = list(session.history[:approval_message_index])
            session.history.extend(continued_messages)
            dispatch = ApprovedToolDispatch(
                session=session,
                continued_messages=continued_messages,
                outbound_content_blocks=[],
                step=_approval_step_number(approval),
                tool_call_id=approved_result.call_id,
                result_sha256=_json_sha256(tool_result_contents),
            )
            _remember_approved_tool_dispatch(
                session,
                approval=approval,
                dispatch=dispatch,
            )
            receipt = _approved_tool_dispatch_receipt(session, approval)
            _remember_manual_reconciliation(
                session,
                approval=approval,
                approved_tool_receipt_sha256=receipt["receipt_sha256"],
                result_content_sha256=_content_sha256(result_content),
            )
            await asyncio.to_thread(self._session_store.save_session, session)

            trace_callback, _active_trace_run_id = self._build_trace_callback(
                session.name,
                trace_run_id=trace_run_id,
            )
            if trace_callback is not None:
                for result, message in zip(all_results, continued_messages):
                    await trace_callback(
                        "tool_result",
                        {
                            "step": _approval_step_number(approval),
                            "tool_name": result.tool_name,
                            "tool_call_id": result.call_id,
                            "is_error": result.is_error,
                            "message": _message_to_trace_dict(message),
                            "source": (
                                "manual_reconciliation"
                                if result is approved_result
                                else "manual_reconciliation_sibling"
                            ),
                        },
                    )

            return dispatch

    async def recover_manual_reconciled_approved_tool(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
        expected_result_content: str | None = None,
    ) -> ApprovedToolDispatch | None:
        """Recover a checkpoint only when its receipt has manual provenance."""

        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            manual_marker = _manual_reconciliation_marker(session, approval)
            if manual_marker is None:
                return None
            receipt = _approved_tool_dispatch_marker(session, approval)
            if receipt is None:
                raise RuntimeError(
                    "Manual reconciliation approved-tool receipt is missing"
                )
            if (
                manual_marker["approved_tool_receipt_sha256"]
                != _approved_tool_dispatch_receipt(session, approval)[
                    "receipt_sha256"
                ]
            ):
                raise RuntimeError(
                    "Manual reconciliation approved-tool receipt does not match"
                )
            persisted_result_content = _manual_reconciled_result_content(
                session,
                approval,
            )
            if manual_marker["result_content_sha256"] != _content_sha256(
                persisted_result_content
            ):
                raise RuntimeError(
                    "Manual reconciliation result content does not match"
                )
            if expected_result_content is not None:
                _validate_reconciled_result_content(expected_result_content)
                if _content_sha256(expected_result_content) != manual_marker[
                    "result_content_sha256"
                ]:
                    raise RuntimeError(
                        "Manual reconciliation result differs from the persisted result"
                    )
            return ApprovedToolDispatch(
                session=session,
                continued_messages=[],
                outbound_content_blocks=receipt["outbound_content_blocks"],
                step=_approval_step_number(approval),
                tool_call_id=receipt["tool_call_id"],
                result_sha256=receipt["result_sha256"],
                status=receipt["status"],
                pending_user_input=receipt["pending_user_input"],
            )

    async def has_persisted_pending_approval(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
    ) -> bool:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            try:
                _find_pending_approval_tool_call(session.history, approval)
            except RuntimeError:
                return False
            return True

    async def continue_after_approved_tool(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
        execution_context: ToolExecutionContext,
        dispatch: ApprovedToolDispatch | None = None,
        transient_system_messages: Sequence[str] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_run_id: str | None = None,
        provider=None,
    ) -> SessionRunResult:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            base_context = execution_context.with_approval("")
            tool_registry, skill_system_messages = await self._resume_tool_registry(
                session,
                execution_context=base_context,
            )
            trace_callback, active_trace_run_id = self._build_trace_callback(
                session.name,
                trace_run_id=trace_run_id,
            )
            turn_agent = self._agent
            if provider is not None:
                turn_agent = AgentCore(
                    provider,
                    system_prompt=self._agent.system_prompt,
                    memory_support=self._agent.memory_support,
                )
            memory_scope = _memory_scope_context(
                session,
                execution_context=base_context,
                memory_support=turn_agent.memory_support,
            )
            with bind_memory_scope(memory_scope):
                result = await turn_agent.continue_with_tools(
                    history=list(session.history),
                    continued_messages=(
                        dispatch.continued_messages if dispatch is not None else []
                    ),
                    outbound_content_blocks=(
                        dispatch.outbound_content_blocks if dispatch is not None else []
                    ),
                    compressed_summary=session.compressed_summary,
                    tool_registry=tool_registry,
                    extra_system_messages=skill_system_messages or None,
                    transient_system_messages=transient_system_messages,
                    temperature=(
                        self._default_temperature
                        if temperature is None
                        else temperature
                    ),
                    max_tokens=(
                        self._default_max_tokens
                        if max_tokens is None
                        else max_tokens
                    ),
                    start_step=_approval_step_number(approval) + 1,
                    max_steps=self._default_max_steps,
                    trace_callback=trace_callback,
                )
            session.history = list(result.history)
            session.compressed_summary = result.compressed_summary
            _remember_approval_continuation(
                session,
                approval=approval,
                result=result,
            )
            await asyncio.to_thread(self._session_store.save_session, session)
            return SessionRunResult(
                session=session,
                agent_result=result,
                trace_run_id=active_trace_run_id,
            )

    async def recover_checkpointed_continuation(
        self,
        session_name: str,
        *,
        approval: ApprovalRequest,
        trace_run_id: str | None = None,
    ) -> SessionRunResult | None:
        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            marker = _approval_continuation_marker(session, approval)
            if marker is None:
                return None
            return _recover_continuation_from_session(
                session,
                response_sha256=marker["response_sha256"],
                status=marker["status"],
                steps=marker["steps"],
                trace_run_id=trace_run_id,
                response_index=marker["response_index"],
                history_length=marker["history_length"],
                pending_user_input=marker["pending_user_input"],
                outbound_content_blocks=marker["outbound_content_blocks"],
            )

    async def recover_completed_continuation(
        self,
        session_name: str,
        *,
        response_sha256: str,
        status: str,
        steps: int,
        trace_run_id: str | None = None,
    ) -> SessionRunResult:
        """Rebuild a completed continuation from persisted session history."""

        lock = await self._session_lock(session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            return _recover_continuation_from_session(
                session,
                response_sha256=response_sha256,
                status=status,
                steps=steps,
                trace_run_id=trace_run_id,
            )

    async def _resume_tool_registry(
        self,
        session: ChatSession,
        *,
        execution_context: ToolExecutionContext,
    ) -> tuple[ToolRegistry, list[str]]:
        if self._tool_registry_factory is None:
            raise RuntimeError("Tool registry is unavailable for approval resume")
        registry = await asyncio.to_thread(
            self._tool_registry_factory,
            session.name,
            False,
        )
        if registry is None:
            raise RuntimeError("Tools are disabled for approval resume")

        extra_system_messages: list[str] = []
        if self._skill_registry is not None:
            active_skill_names = self._skill_registry.active_skill_names_from_history(
                session.history
            )
            registry = registry.copy()
            registry.register_many(
                self._skill_registry.create_tools(
                    active_skill_names=active_skill_names
                )
            )
            catalog_prompt = self._skill_registry.build_catalog_prompt(
                active_skill_names=active_skill_names
            )
            if catalog_prompt:
                extra_system_messages.append(catalog_prompt)
        return registry.with_execution_context(execution_context), extra_system_messages

    async def load_trace_events(
        self,
        session_name: str,
        run_id: str,
    ) -> list[dict[str, Any]]:
        if self._trace_store is None or not run_id.strip():
            return []
        return await asyncio.to_thread(
            self._trace_store.read_events,
            session_name,
            run_id,
        )

    def create_trace_run_id(self) -> str | None:
        if self._trace_store is None:
            return None
        return self._trace_store.create_run_id()

    async def _session_lock(self, session_name: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(session_name)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[session_name] = lock
            return lock

    async def _is_session_deleted(self, session_name: str) -> bool:
        async with self._deleted_sessions_guard:
            return session_name in self._deleted_sessions

    def _build_trace_callback(
        self,
        session_name: str,
        *,
        trace_run_id: str | None = None,
    ) -> tuple[TraceCallback | None, str | None]:
        if self._trace_store is None:
            return None, None

        run_id = trace_run_id or self._trace_store.create_run_id()

        async def callback(event: str, data: dict[str, Any]) -> None:
            await asyncio.to_thread(
                self._trace_store.append_event,
                session_name,
                run_id,
                event,
                dict(data),
            )

        return callback, run_id


def _memory_scope_context(
    session: ChatSession,
    *,
    execution_context: ToolExecutionContext | None,
    memory_support: Any | None,
) -> MemoryScopeContext | None:
    if memory_support is None:
        return None
    owner_user_id = (
        str(execution_context.user_id or "").strip()
        if execution_context is not None
        else str(getattr(memory_support, "owner_user_id", "") or "").strip()
    )
    if not owner_user_id:
        return None
    raw_character_name = session.metadata.get("role_name", "default")
    character_name = normalize_name_token(str(raw_character_name or "default"))
    return MemoryScopeContext(
        owner_user_id=owner_user_id,
        session_name=session.name,
        character_name=character_name or "default",
        run_id=(
            str(execution_context.run_id or "").strip()
            if execution_context is not None
            else f"interactive-{session.name}"
        ),
        privacy_mode=(
            bool(execution_context.privacy_mode)
            if execution_context is not None
            else False
        ),
    )


def _message_to_trace_dict(message: LLMMessage) -> dict[str, Any]:
    return {
        "role": message.role,
        "content": message.content,
        "content_text": message_content_to_text(message.content),
        "name": message.name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": [
            {
                "id": tool_call.id,
                "name": tool_call.name,
                "arguments": tool_call.arguments,
            }
            for tool_call in message.tool_calls
        ],
    }


def _find_pending_approval_tool_call(
    history: Sequence[LLMMessage],
    approval: ApprovalRequest,
):
    approval_message_index = -1
    for index in range(len(history) - 1, -1, -1):
        message = history[index]
        if message.role != "tool" or message.tool_call_id != approval.tool_call_id:
            continue
        try:
            payload = json.loads(message.content_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        approval_payload = payload.get("result", payload)
        if not isinstance(approval_payload, dict):
            continue
        if approval_payload.get("status") != "approval_required":
            continue
        if (
            str(approval_payload.get("approval_id", ""))
            != approval.approval_id
        ):
            continue
        approval_message_index = index
        break
    if approval_message_index < 0:
        raise RuntimeError("Pending approval tool result was not found in session history")

    for index in range(approval_message_index - 1, -1, -1):
        message = history[index]
        if message.role != "assistant":
            continue
        for tool_call in message.tool_calls:
            if tool_call.id != approval.tool_call_id:
                continue
            if tool_call.name != approval.tool_name:
                raise RuntimeError("Pending approval tool name does not match history")
            try:
                arguments = json.loads(tool_call.arguments or "{}")
            except (TypeError, ValueError) as exc:
                raise RuntimeError(
                    "Pending approval tool arguments are invalid"
                ) from exc
            if not isinstance(arguments, dict):
                raise RuntimeError("Pending approval tool arguments must be an object")
            if tool_arguments_sha256(arguments) != approval.arguments_sha256:
                raise RuntimeError("Pending approval arguments digest does not match")
            return approval_message_index, tool_call, list(
                message.tool_calls[message.tool_calls.index(tool_call) + 1 :]
            )
    raise RuntimeError("Pending approval tool call was not found in session history")


def _approval_step_number(approval: ApprovalRequest) -> int:
    try:
        return max(int(approval.step_id), 1)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Pending approval step is invalid") from exc


def _message_sha256(message: LLMMessage) -> str:
    payload = json.dumps(
        _message_to_trace_dict(message),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _history_sha256(history: Sequence[LLMMessage]) -> str:
    return _json_sha256([_message_to_trace_dict(message) for message in history])


def _remember_approved_tool_dispatch(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    dispatch: ApprovedToolDispatch,
) -> None:
    receipt: dict[str, Any] = {
        "version": 1,
        "durable_run_id": f"approval-{approval.approval_id}",
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "history_length": len(session.history),
        "history_sha256": _history_sha256(session.history),
        "tool_call_id": dispatch.tool_call_id,
        "result_sha256": dispatch.result_sha256,
        "status": dispatch.status,
        "pending_user_input": dict(dispatch.pending_user_input),
        "outbound_content_blocks": [
            dict(block)
            for block in dispatch.outbound_content_blocks
            if isinstance(block, dict)
        ],
    }
    receipt["receipt_sha256"] = _json_sha256(receipt)
    metadata = dict(session.metadata)
    existing = metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = receipt
    while len(markers) > _MAX_APPROVED_TOOL_DISPATCH_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_APPROVED_TOOL_DISPATCHES_METADATA_KEY] = markers
    session.metadata = metadata


def _approved_tool_dispatch_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any] | None:
    markers = session.metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        return None
    expected_fields = {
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
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Approved tool checkpoint schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Approved tool checkpoint version is invalid")
    if marker.get("durable_run_id") != f"approval-{approval.approval_id}":
        raise RuntimeError("Approved tool checkpoint run is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Approved tool checkpoint scope is invalid")
    receipt_payload = dict(marker)
    receipt_sha256 = str(receipt_payload.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != _json_sha256(receipt_payload):
        raise RuntimeError("Approved tool checkpoint receipt is invalid")
    try:
        history_length = int(marker.get("history_length", -1))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Approved tool checkpoint history is invalid") from exc
    if history_length < 1 or len(session.history) < history_length:
        raise RuntimeError("Approved tool checkpoint history is invalid")
    history_sha256 = str(marker.get("history_sha256", "")).strip().lower()
    result_sha256 = str(marker.get("result_sha256", "")).strip().lower()
    for label, digest in (
        ("history", history_sha256),
        ("result", result_sha256),
    ):
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise RuntimeError(f"Approved tool checkpoint {label} digest is invalid")
    if _history_sha256(session.history[:history_length]) != history_sha256:
        raise RuntimeError("Approved tool checkpoint history digest does not match")
    tool_call_id = str(marker.get("tool_call_id", "")).strip()
    if not tool_call_id or tool_call_id != approval.tool_call_id:
        raise RuntimeError("Approved tool checkpoint call is invalid")
    status = str(marker.get("status", "")).strip()
    if status not in {"completed", "waiting_for_input", "waiting_for_approval"}:
        raise RuntimeError("Approved tool checkpoint status is invalid")
    pending_user_input = marker.get("pending_user_input")
    if not isinstance(pending_user_input, dict):
        raise RuntimeError("Approved tool checkpoint input is invalid")
    outbound_content_blocks = marker.get("outbound_content_blocks")
    if not isinstance(outbound_content_blocks, list) or any(
        not isinstance(block, dict) for block in outbound_content_blocks
    ):
        raise RuntimeError("Approved tool checkpoint output is invalid")
    return {
        "tool_call_id": tool_call_id,
        "result_sha256": result_sha256,
        "status": status,
        "pending_user_input": dict(pending_user_input),
        "outbound_content_blocks": [
            dict(block) for block in outbound_content_blocks
        ],
    }


def _approved_tool_dispatch_receipt(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any]:
    markers = session.metadata.get(_APPROVED_TOOL_DISPATCHES_METADATA_KEY)
    if not isinstance(markers, dict):
        raise RuntimeError("Approved tool checkpoint receipt is missing")
    receipt = markers.get(approval.approval_id)
    if not isinstance(receipt, dict):
        raise RuntimeError("Approved tool checkpoint receipt is missing")
    return receipt


def _remember_manual_reconciliation(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    approved_tool_receipt_sha256: str,
    result_content_sha256: str,
) -> None:
    marker: dict[str, Any] = {
        "version": 1,
        "reconciliation_run_id": (
            f"manual-reconciliation-{approval.approval_id}"
        ),
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "approved_tool_receipt_sha256": approved_tool_receipt_sha256,
        "result_content_sha256": result_content_sha256,
    }
    marker["marker_sha256"] = _json_sha256(marker)
    metadata = dict(session.metadata)
    existing = metadata.get(_MANUAL_RECONCILIATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = marker
    while len(markers) > _MAX_MANUAL_RECONCILIATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_MANUAL_RECONCILIATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def _manual_reconciliation_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, str] | None:
    markers = session.metadata.get(_MANUAL_RECONCILIATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        raise RuntimeError("Manual reconciliation marker is invalid")
    expected_fields = {
        "version",
        "reconciliation_run_id",
        "scope_sha256",
        "approved_tool_receipt_sha256",
        "result_content_sha256",
        "marker_sha256",
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Manual reconciliation marker schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Manual reconciliation marker version is invalid")
    if marker.get("reconciliation_run_id") != (
        f"manual-reconciliation-{approval.approval_id}"
    ):
        raise RuntimeError("Manual reconciliation marker run is invalid")
    marker_payload = dict(marker)
    marker_sha256 = str(marker_payload.pop("marker_sha256", "")).strip()
    if marker_sha256 != _json_sha256(marker_payload):
        raise RuntimeError("Manual reconciliation marker is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Manual reconciliation marker scope is invalid")
    for field_name in (
        "approved_tool_receipt_sha256",
        "result_content_sha256",
    ):
        digest = str(marker.get(field_name, "")).strip().lower()
        if len(digest) != 64 or any(
            character not in "0123456789abcdef" for character in digest
        ):
            raise RuntimeError(
                f"Manual reconciliation marker {field_name} is invalid"
            )
    return {
        "approved_tool_receipt_sha256": str(
            marker["approved_tool_receipt_sha256"]
        ),
        "result_content_sha256": str(marker["result_content_sha256"]),
    }


def _validate_reconciled_result_content(result_content: str) -> None:
    if not isinstance(result_content, str) or not result_content.strip():
        raise ValueError("Reconciled tool result content must be non-empty")
    if len(result_content.encode("utf-8")) > _MAX_RECONCILED_RESULT_BYTES:
        raise ValueError("Reconciled tool result content exceeds 16 KiB")


def _content_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _manual_reconciliation_sibling_error(tool_call: ToolCall) -> str:
    return json.dumps(
        {
            "error": {
                "code": "manual_reconciliation_sibling_result_unavailable",
                "message": (
                    "The sibling tool outcome is unknown because no durable "
                    "receipt exists. It was not replayed during manual "
                    "reconciliation."
                ),
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
            },
            "ok": False,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _manual_reconciled_result_content(
    session: ChatSession,
    approval: ApprovalRequest,
) -> str:
    for assistant_index in range(len(session.history) - 1, -1, -1):
        message = session.history[assistant_index]
        if message.role != "assistant":
            continue
        if not any(
            tool_call.id == approval.tool_call_id
            and tool_call.name == approval.tool_name
            for tool_call in message.tool_calls
        ):
            continue
        for result in session.history[assistant_index + 1 :]:
            if (
                result.role == "tool"
                and result.tool_call_id == approval.tool_call_id
            ):
                return result.content_text
    raise RuntimeError("Manual reconciliation result content is missing")


def _remember_approval_continuation(
    session: ChatSession,
    *,
    approval: ApprovalRequest,
    result: AgentRunResult,
) -> None:
    response_sha256 = continuation_response_sha256(result.response.message)
    response_index = next(
        (
            index
            for index in range(len(session.history) - 1, -1, -1)
            if session.history[index].role == "assistant"
            and _message_sha256(session.history[index]) == response_sha256
        ),
        -1,
    )
    if response_index < 0:
        raise RuntimeError(
            "Approval continuation response is missing from session history"
        )
    receipt: dict[str, Any] = {
        "version": 1,
        "continuation_run_id": (
            f"approval-continuation-{approval.approval_id}"
        ),
        "scope_sha256": _approval_continuation_scope_sha256(approval),
        "response_index": response_index,
        "response_sha256": response_sha256,
        "history_length": len(session.history),
        "status": str(result.status or "completed"),
        "steps": max(int(result.steps), 1),
        "pending_user_input": (
            dict(result.pending_user_input)
            if isinstance(result.pending_user_input, dict)
            else None
        ),
        "outbound_content_blocks": [
            dict(block)
            for block in result.outbound_content_blocks or []
            if isinstance(block, dict)
        ],
    }
    receipt["receipt_sha256"] = _json_sha256(receipt)
    metadata = dict(session.metadata)
    existing = metadata.get(_APPROVAL_CONTINUATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[approval.approval_id] = receipt
    while len(markers) > _MAX_APPROVAL_CONTINUATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[_APPROVAL_CONTINUATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def _approval_continuation_marker(
    session: ChatSession,
    approval: ApprovalRequest,
) -> dict[str, Any] | None:
    markers = session.metadata.get(_APPROVAL_CONTINUATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(approval.approval_id)
    if not isinstance(marker, dict):
        return None
    expected_fields = {
        "version",
        "continuation_run_id",
        "scope_sha256",
        "response_index",
        "response_sha256",
        "history_length",
        "status",
        "steps",
        "pending_user_input",
        "outbound_content_blocks",
        "receipt_sha256",
    }
    if set(marker) != expected_fields:
        raise RuntimeError("Approval continuation checkpoint schema is invalid")
    if marker.get("version") != 1:
        raise RuntimeError("Approval continuation checkpoint version is invalid")
    if marker.get("continuation_run_id") != (
        f"approval-continuation-{approval.approval_id}"
    ):
        raise RuntimeError("Approval continuation checkpoint run is invalid")
    if marker.get("scope_sha256") != _approval_continuation_scope_sha256(
        approval
    ):
        raise RuntimeError("Approval continuation checkpoint scope is invalid")
    receipt_payload = dict(marker)
    receipt_sha256 = str(receipt_payload.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != _json_sha256(receipt_payload):
        raise RuntimeError("Approval continuation checkpoint receipt is invalid")
    response_sha256 = str(marker.get("response_sha256", "")).strip().lower()
    if len(response_sha256) != 64 or any(
        character not in "0123456789abcdef" for character in response_sha256
    ):
        raise RuntimeError("Approval continuation checkpoint digest is invalid")
    status = str(marker.get("status", "")).strip()
    if status not in {"completed", "waiting_for_input", "waiting_for_approval"}:
        raise RuntimeError("Approval continuation checkpoint status is invalid")
    try:
        steps = max(int(marker.get("steps", 1)), 1)
        response_index = int(marker.get("response_index", -1))
        history_length = int(marker.get("history_length", -1))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "Approval continuation checkpoint numeric fields are invalid"
        ) from exc
    if response_index < 0 or history_length <= response_index:
        raise RuntimeError("Approval continuation checkpoint history is invalid")
    pending_user_input = marker.get("pending_user_input")
    if pending_user_input is not None and not isinstance(pending_user_input, dict):
        raise RuntimeError("Approval continuation checkpoint input is invalid")
    outbound_content_blocks = marker.get("outbound_content_blocks")
    if not isinstance(outbound_content_blocks, list) or any(
        not isinstance(block, dict) for block in outbound_content_blocks
    ):
        raise RuntimeError("Approval continuation checkpoint output is invalid")
    return {
        "response_sha256": response_sha256,
        "status": status,
        "steps": steps,
        "response_index": response_index,
        "history_length": history_length,
        "pending_user_input": (
            dict(pending_user_input)
            if isinstance(pending_user_input, dict)
            else None
        ),
        "outbound_content_blocks": [
            dict(block) for block in outbound_content_blocks
        ],
    }


def _recover_continuation_from_session(
    session: ChatSession,
    *,
    response_sha256: str,
    status: str,
    steps: int,
    trace_run_id: str | None,
    response_index: int | None = None,
    history_length: int | None = None,
    pending_user_input: dict[str, Any] | None = None,
    outbound_content_blocks: list[dict[str, Any]] | None = None,
) -> SessionRunResult:
    if history_length is not None and len(session.history) != history_length:
        raise RuntimeError(
            "Completed approval continuation history length does not match"
        )
    if response_index is None:
        response_message = next(
            (
                message
                for message in reversed(session.history)
                if message.role == "assistant"
            ),
            None,
        )
    elif 0 <= response_index < len(session.history):
        response_message = session.history[response_index]
    else:
        response_message = None
    if response_message is None:
        raise RuntimeError(
            "Completed approval continuation has no assistant response"
        )
    if _message_sha256(response_message) != response_sha256:
        raise RuntimeError(
            "Completed approval continuation response digest does not match"
        )
    if status == "waiting_for_input" and pending_user_input is None:
        pending_user_input = _recover_pending_user_input(
            session.history,
            status=status,
        )
    response = LLMResponse(
        message=response_message,
        model="recovered",
        finish_reason="stop",
    )
    return SessionRunResult(
        session=session,
        agent_result=AgentRunResult(
            response=response,
            new_messages=[response_message],
            history=list(session.history),
            steps=max(int(steps), 1),
            compressed_summary=session.compressed_summary,
            outbound_content_blocks=list(outbound_content_blocks or []),
            status=status,
            pending_user_input=pending_user_input,
        ),
        trace_run_id=trace_run_id,
    )


def _approval_continuation_scope_sha256(
    approval: ApprovalRequest,
) -> str:
    return _json_sha256(
        {
            "user_id": approval.user_id,
            "session_name": approval.session_name,
            "job_id": approval.run_id,
            "approval_id": approval.approval_id,
            "step_id": approval.step_id,
            "tool_call_id": approval.tool_call_id,
            "tool_name": approval.tool_name,
            "arguments_sha256": approval.arguments_sha256,
        }
    )


def _json_sha256(value: object) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _recover_pending_user_input(
    history: Sequence[LLMMessage],
    *,
    status: str,
) -> dict[str, Any] | None:
    if status != "waiting_for_input":
        return None
    for message in reversed(history):
        if message.role != "tool":
            continue
        try:
            payload = json.loads(message.content_text)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        result = payload.get("result")
        if not isinstance(result, dict) or result.get("kind") != "user_input_request":
            continue
        request = result.get("request")
        if isinstance(request, dict):
            return dict(request)
    raise RuntimeError("Waiting user-input continuation metadata is unavailable")


def continuation_response_sha256(message: LLMMessage) -> str:
    return _message_sha256(message)
