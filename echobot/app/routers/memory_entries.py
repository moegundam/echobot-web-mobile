from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from ...memory import MemoryConflictError, MemoryEntry
from ...memory.models import MemoryScopeContext
from ...runtime.sessions import normalize_session_name
from ..auth import AccessRole
from ..memory_schemas import (
    CreateMemoryEntryRequest,
    DeleteMemoryEntryRequest,
    MemoryAuditListResponse,
    MemoryAuditResponse,
    MemoryEntriesResponse,
    MemoryEntryResponse,
    MemoryConflictResponse,
    MemoryInsightsResponse,
    MemoryInsightsRequest,
    ReviewMemoryEntryRequest,
)
from ..state import (
    get_app_runtime,
    get_request_access_role,
    require_admin_user,
    require_operator_user,
)


router = APIRouter(
    prefix="/memory",
    tags=["memory"],
    dependencies=[Depends(require_operator_user)],
)


def _require_json_request(request: Request) -> None:
    _require_json_content_type(request)


@router.post("/entries/insights", response_model=MemoryInsightsResponse)
async def memory_insights(
    payload: MemoryInsightsRequest,
    response: Response,
    _content_type: None = Depends(_require_json_request),
    runtime=Depends(get_app_runtime),
    _access_role: AccessRole = Depends(get_request_access_role),
) -> MemoryInsightsResponse:
    """Expose retrieval scope and budget facts for human review only."""
    del _content_type
    response.headers["Cache-Control"] = "no-store"
    session = await _require_session(runtime, payload.session_name)
    facts = await asyncio.to_thread(
        _memory_service(runtime).inspect_context,
        context=MemoryScopeContext(
            owner_user_id=runtime.context.owner_user_id,
            session_name=session,
        ),
        query=payload.query,
        max_context_chars=payload.max_context_chars,
    )
    allowed_ids = {entry.memory_id for entry in facts["entries"]}
    support = getattr(runtime.context, "memory_support", None)
    recent_retrieval_ids = getattr(support, "recent_retrieval_ids", None)
    retrieved_ids = (
        () if not callable(recent_retrieval_ids) else recent_retrieval_ids(session)
    )
    return MemoryInsightsResponse(
        entries=[_entry_response(entry) for entry in facts["entries"]],
        duplicate_groups=facts["duplicate_groups"],
        possible_conflicts=[MemoryConflictResponse(**item) for item in facts["possible_conflicts"]],
        context_entry_ids=facts["context_entry_ids"],
        retrieved_entry_ids=[
            memory_id for memory_id in retrieved_ids if memory_id in allowed_ids
        ],
        context_characters=facts["context_characters"],
        context_budget_characters=facts["context_budget_characters"],
    )


@router.get("/entries", response_model=MemoryEntriesResponse)
async def list_memory_entries(
    scope_kind: str | None = Query(default=None),
    scope_key: str | None = Query(default=None),
    review_status: str | None = Query(default=None),
    session_name: str | None = Query(default=None),
    include_inactive: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=500),
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> MemoryEntriesResponse:
    service = _memory_service(runtime)
    if access_role is AccessRole.OPERATOR:
        canonical_session = await _require_session(runtime, session_name)
        if scope_kind not in {None, "session"}:
            raise HTTPException(status_code=403, detail="Operator memory scope is session-only")
        if scope_key is not None and normalize_session_name(scope_key) != canonical_session:
            raise HTTPException(status_code=403, detail="Operator session scope does not match")
        scope_kind = "session"
        scope_key = canonical_session
    elif scope_kind == "session" and scope_key:
        scope_key = await _require_session(runtime, scope_key)
    try:
        entries = await asyncio.to_thread(
            service.list_entries,
            scope_kind=scope_kind,
            scope_key=scope_key,
            review_status=review_status,
            include_inactive=include_inactive,
            limit=limit,
        )
    except (ValueError, PermissionError) as exc:
        raise _memory_http_error(exc) from exc
    return MemoryEntriesResponse(entries=[_entry_response(entry) for entry in entries])


@router.get("/entries/{memory_id}", response_model=MemoryEntryResponse)
async def get_memory_entry(
    memory_id: str,
    session_name: str | None = Query(default=None),
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> MemoryEntryResponse:
    service = _memory_service(runtime)
    try:
        entry = await asyncio.to_thread(service.get, memory_id, include_inactive=True)
        await _authorize_entry(runtime, access_role, entry, session_name=session_name)
    except (KeyError, ValueError, PermissionError) as exc:
        raise _memory_http_error(exc) from exc
    return _entry_response(entry)


@router.post(
    "/entries",
    response_model=MemoryEntryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_memory_entry(
    payload: CreateMemoryEntryRequest,
    _content_type: None = Depends(_require_json_request),
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
    actor_user_id: str = Depends(require_operator_user),
) -> MemoryEntryResponse:
    del _content_type
    async with _memory_mutation_guard(runtime):
        service = _memory_service(runtime)
        scope_kind = payload.scope_kind
        scope_key = payload.scope_key
        if access_role is AccessRole.OPERATOR:
            if scope_kind != "session":
                raise HTTPException(
                    status_code=403,
                    detail="Operator memory scope is session-only",
                )
            canonical_session = await _require_session(runtime, payload.session_name)
            if normalize_session_name(scope_key) != canonical_session:
                raise HTTPException(
                    status_code=403,
                    detail="Operator session scope does not match",
                )
            scope_key = canonical_session
        elif scope_kind == "session":
            scope_key = await _require_session(runtime, scope_key)
        elif scope_kind == "character":
            scope_key = await _require_character(runtime, scope_key)
        elif scope_kind == "user":
            scope_key = runtime.context.owner_user_id
        try:
            entry = await asyncio.to_thread(
                service.create,
                content=payload.content,
                scope_kind=scope_kind,
                scope_key=scope_key,
                source_kind="manual_api",
                source_ref=f"api:{uuid4().hex}",
                source_session_name=(scope_key if scope_kind == "session" else ""),
                source_character_name=(scope_key if scope_kind == "character" else ""),
                actor_user_id=actor_user_id or runtime.context.owner_user_id,
                expires_at=payload.expires_at,
            )
        except (ValueError, PermissionError) as exc:
            raise _memory_http_error(exc) from exc
    return _entry_response(entry)


@router.patch("/entries/{memory_id}", response_model=MemoryEntryResponse)
async def review_memory_entry(
    memory_id: str,
    payload: ReviewMemoryEntryRequest,
    _content_type: None = Depends(_require_json_request),
    session_name: str | None = Query(default=None),
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
    actor_user_id: str = Depends(require_operator_user),
) -> MemoryEntryResponse:
    del _content_type
    async with _memory_mutation_guard(runtime):
        service = _memory_service(runtime)
        try:
            current = await asyncio.to_thread(
                service.get,
                memory_id,
                include_inactive=True,
            )
            await _authorize_entry(runtime, access_role, current, session_name=session_name)
            if access_role is AccessRole.OPERATOR and (
                payload.target_scope_kind is not None
                or payload.target_scope_key is not None
            ):
                raise PermissionError("Operator cannot reassign memory scope")
            target_scope_kind = payload.target_scope_kind
            target_scope_key = payload.target_scope_key
            if access_role is AccessRole.ADMIN and (
                target_scope_kind is not None or target_scope_key is not None
            ):
                target_scope_kind, target_scope_key = await _validated_target_scope(
                    runtime,
                    current,
                    target_scope_kind=target_scope_kind,
                    target_scope_key=target_scope_key,
                )
            entry = await asyncio.to_thread(
                service.review,
                memory_id,
                action=payload.action,
                expected_revision=payload.expected_revision,
                actor_user_id=actor_user_id or runtime.context.owner_user_id,
                reason=payload.reason,
                expires_at=payload.expires_at,
                target_scope_kind=target_scope_kind,
                target_scope_key=target_scope_key,
                required_scope_kind=(
                    current.scope_kind if access_role is AccessRole.OPERATOR else None
                ),
                required_scope_key=(
                    current.scope_key if access_role is AccessRole.OPERATOR else None
                ),
            )
        except (KeyError, ValueError, PermissionError, MemoryConflictError) as exc:
            raise _memory_http_error(exc) from exc
    return _entry_response(entry)


@router.delete("/entries/{memory_id}", response_model=MemoryEntryResponse)
async def delete_memory_entry(
    memory_id: str,
    payload: DeleteMemoryEntryRequest,
    _content_type: None = Depends(_require_json_request),
    session_name: str | None = Query(default=None),
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
    actor_user_id: str = Depends(require_operator_user),
) -> MemoryEntryResponse:
    del _content_type
    async with _memory_mutation_guard(runtime):
        service = _memory_service(runtime)
        try:
            current = await asyncio.to_thread(
                service.get,
                memory_id,
                include_inactive=True,
            )
            await _authorize_entry(runtime, access_role, current, session_name=session_name)
            entry = await asyncio.to_thread(
                service.delete,
                memory_id,
                expected_revision=payload.expected_revision,
                actor_user_id=actor_user_id or runtime.context.owner_user_id,
                reason=payload.reason,
                required_scope_kind=(
                    current.scope_kind if access_role is AccessRole.OPERATOR else None
                ),
                required_scope_key=(
                    current.scope_key if access_role is AccessRole.OPERATOR else None
                ),
            )
        except (KeyError, ValueError, PermissionError, MemoryConflictError) as exc:
            raise _memory_http_error(exc) from exc
    return _entry_response(entry)


@router.get(
    "/audit",
    response_model=MemoryAuditListResponse,
    dependencies=[Depends(require_admin_user)],
)
async def list_memory_audit(
    memory_id: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    runtime=Depends(get_app_runtime),
) -> MemoryAuditListResponse:
    service = _memory_service(runtime)
    audit = await asyncio.to_thread(
        service.list_audit,
        memory_id=memory_id,
        limit=limit,
    )
    return MemoryAuditListResponse(
        audit=[
            MemoryAuditResponse(
                audit_id=item.audit_id,
                memory_id=item.memory_id,
                actor_user_id=item.actor_user_id,
                action=item.action,
                reason=item.reason,
                result=item.result,
                before_revision=item.before_revision,
                after_revision=item.after_revision,
                created_at=item.created_at,
            )
            for item in audit
        ]
    )


def _memory_service(runtime):
    memory_support = getattr(runtime.context, "memory_support", None)
    service = getattr(memory_support, "service", None)
    if service is None:
        raise HTTPException(status_code=503, detail="Memory v2 is unavailable")
    return service


@asynccontextmanager
async def _memory_mutation_guard(runtime):
    lock = getattr(runtime, "session_binding_lock", None)
    if lock is None:
        yield
        return
    async with lock:
        yield


async def _require_session(runtime, session_name: str | None) -> str:
    cleaned = str(session_name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="session_name is required")
    try:
        session = await runtime.session_service.load_session(cleaned)
    except (FileNotFoundError, KeyError, ValueError):
        raise HTTPException(status_code=404, detail="Session not found") from None
    return normalize_session_name(session.name)


async def _authorize_entry(
    runtime,
    access_role: AccessRole,
    entry: MemoryEntry,
    *,
    session_name: str | None,
) -> None:
    if access_role is AccessRole.ADMIN:
        return
    canonical_session = await _require_session(runtime, session_name)
    if entry.scope_kind != "session" or entry.scope_key != canonical_session:
        raise PermissionError("Operator cannot access memory outside the selected session")


async def _validated_target_scope(
    runtime,
    current: MemoryEntry,
    *,
    target_scope_kind: str | None,
    target_scope_key: str | None,
) -> tuple[str, str]:
    scope_kind = target_scope_kind or current.scope_kind
    scope_key = str(target_scope_key or current.scope_key).strip()
    if scope_kind == "session":
        return scope_kind, await _require_session(runtime, scope_key)
    if scope_kind == "character":
        return scope_kind, await _require_character(runtime, scope_key)
    if scope_kind == "user":
        return scope_kind, runtime.context.owner_user_id
    raise HTTPException(status_code=400, detail="Unsupported memory scope")


async def _require_character(runtime, role_name: str | None) -> str:
    cleaned = str(role_name or "").strip()
    if not cleaned:
        raise HTTPException(status_code=400, detail="Character scope key is required")
    try:
        role = await runtime.role_service.get_role(cleaned)
    except (FileNotFoundError, KeyError, ValueError):
        raise HTTPException(status_code=404, detail="Character not found") from None
    return role.name


def _entry_response(entry: MemoryEntry) -> MemoryEntryResponse:
    return MemoryEntryResponse(
        memory_id=entry.memory_id,
        scope_kind=entry.scope_kind,
        scope_key=entry.scope_key,
        content=entry.content,
        source_kind=entry.source_kind,
        source_ref=entry.source_ref,
        source_session_name=entry.source_session_name,
        source_character_name=entry.source_character_name,
        review_status=entry.review_status,
        review_reason=entry.review_reason,
        reviewed_at=entry.reviewed_at,
        reviewed_by=entry.reviewed_by,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
        expires_at=entry.expires_at,
        deleted_at=entry.deleted_at,
        revision=entry.revision,
    )


def _memory_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="Memory entry not found")
    if isinstance(exc, PermissionError):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, MemoryConflictError):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def _require_json_content_type(request: Request) -> None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=415,
            detail="Content-Type must be application/json",
        )


__all__ = ["router"]
