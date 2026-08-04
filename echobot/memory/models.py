from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class MemoryScopeKind(str, Enum):
    USER = "user"
    SESSION = "session"
    CHARACTER = "character"


class MemoryReviewStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    EXPIRED = "expired"


class MemoryConflictError(RuntimeError):
    """Raised when an optimistic memory update uses a stale revision."""


@dataclass(slots=True, frozen=True)
class MemoryScopeContext:
    owner_user_id: str
    session_name: str = ""
    character_name: str = ""
    run_id: str = ""
    privacy_mode: bool = False


@dataclass(slots=True, frozen=True)
class MemoryEntry:
    memory_id: str
    owner_user_id: str
    scope_kind: str
    scope_key: str
    content: str
    source_kind: str
    source_ref: str
    source_session_name: str
    source_character_name: str
    actor_user_id: str
    review_status: str
    review_reason: str
    reviewed_at: datetime | None
    reviewed_by: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    deleted_at: datetime | None
    revision: int
    content_digest: str


@dataclass(slots=True, frozen=True)
class MemoryAuditEntry:
    audit_id: str
    memory_id: str
    owner_user_id: str
    actor_user_id: str
    action: str
    reason: str
    result: str
    before_revision: int | None
    after_revision: int | None
    created_at: datetime


@dataclass(slots=True, frozen=True)
class MemoryScopeDeletionReceipt:
    owner_user_id: str
    scope_kind: str
    scope_key: str
    deleted_at: datetime
    count: int


_CURRENT_MEMORY_SCOPE: ContextVar[MemoryScopeContext | None] = ContextVar(
    "echobot_memory_scope",
    default=None,
)


@contextmanager
def bind_memory_scope(context: MemoryScopeContext | None) -> Iterator[None]:
    token = _CURRENT_MEMORY_SCOPE.set(context)
    try:
        yield
    finally:
        _CURRENT_MEMORY_SCOPE.reset(token)


def current_memory_scope() -> MemoryScopeContext | None:
    return _CURRENT_MEMORY_SCOPE.get()


__all__ = [
    "MemoryAuditEntry",
    "MemoryConflictError",
    "MemoryEntry",
    "MemoryReviewStatus",
    "MemoryScopeDeletionReceipt",
    "MemoryScopeContext",
    "MemoryScopeKind",
    "bind_memory_scope",
    "current_memory_scope",
]
