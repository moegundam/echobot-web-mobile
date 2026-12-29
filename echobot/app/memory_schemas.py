from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


MemoryScopeLiteral = Literal["user", "session", "character"]
MemoryStatusLiteral = Literal["pending", "accepted", "rejected", "expired"]
MemoryReviewActionLiteral = Literal["accept", "reject", "snooze", "set_expiry"]


class MemoryEntryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    memory_id: str
    scope_kind: MemoryScopeLiteral
    scope_key: str
    content: str
    source_kind: str
    source_ref: str
    source_session_name: str
    source_character_name: str
    review_status: MemoryStatusLiteral
    review_reason: str
    reviewed_at: datetime | None
    reviewed_by: str
    created_at: datetime
    updated_at: datetime
    expires_at: datetime | None
    deleted_at: datetime | None
    revision: int


class MemoryEntriesResponse(BaseModel):
    entries: list[MemoryEntryResponse] = Field(default_factory=list)


class MemoryConflictResponse(BaseModel):
    entry_ids: list[str] = Field(default_factory=list)
    reason: str


class MemoryInsightsResponse(BaseModel):
    """Read-only review facts for the current, already authorized memory scope."""

    entries: list[MemoryEntryResponse] = Field(default_factory=list)
    duplicate_groups: list[list[str]] = Field(default_factory=list)
    possible_conflicts: list[MemoryConflictResponse] = Field(default_factory=list)
    context_entry_ids: list[str] = Field(default_factory=list)
    retrieved_entry_ids: list[str] = Field(default_factory=list)
    context_characters: int = Field(ge=0)
    context_budget_characters: int = Field(ge=1)


class MemoryInsightsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    session_name: str = Field(..., min_length=1, max_length=128)
    query: str = Field(default="", max_length=2048)
    max_context_chars: int = Field(default=4000, ge=1, le=32 * 1024)


class CreateMemoryEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    content: str = Field(..., min_length=1, max_length=16 * 1024)
    scope_kind: MemoryScopeLiteral
    scope_key: str = Field(..., min_length=1, max_length=128)
    session_name: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None


class ReviewMemoryEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: MemoryReviewActionLiteral
    expected_revision: int = Field(..., ge=1)
    reason: str = Field(default="", max_length=1024)
    expires_at: datetime | None = None
    target_scope_kind: MemoryScopeLiteral | None = None
    target_scope_key: str | None = Field(default=None, max_length=128)


class DeleteMemoryEntryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(..., ge=1)
    reason: str = Field(default="", max_length=1024)


class MemoryAuditResponse(BaseModel):
    audit_id: str
    memory_id: str
    actor_user_id: str
    action: str
    reason: str
    result: str
    before_revision: int | None
    after_revision: int | None
    created_at: datetime


class MemoryAuditListResponse(BaseModel):
    audit: list[MemoryAuditResponse] = Field(default_factory=list)


__all__ = [
    "CreateMemoryEntryRequest",
    "DeleteMemoryEntryRequest",
    "MemoryAuditListResponse",
    "MemoryAuditResponse",
    "MemoryEntriesResponse",
    "MemoryEntryResponse",
    "MemoryConflictResponse",
    "MemoryInsightsResponse",
    "MemoryInsightsRequest",
    "ReviewMemoryEntryRequest",
]
