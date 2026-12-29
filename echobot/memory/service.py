from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from ..naming import normalize_name_token
from ..security.sanitizer import sanitize_for_persistence
from .models import (
    MemoryAuditEntry,
    MemoryConflictError,
    MemoryEntry,
    MemoryReviewStatus,
    MemoryScopeDeletionReceipt,
    MemoryScopeContext,
    MemoryScopeKind,
)
from .repository import SQLiteMemoryRepository


_MAX_CONTENT_BYTES = 16 * 1024
_MAX_REASON_BYTES = 1024
_MAX_SOURCE_BYTES = 512
_QUERY_TOKEN_PATTERN = re.compile(r"[\w-]+", re.UNICODE)


def _comparison_text(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _keep_ranked(
    ranked: list[tuple[tuple[object, ...], MemoryEntry]],
    key: tuple[object, ...],
    entry: MemoryEntry,
    limit: int,
) -> None:
    """Keep only the best items while allowing complete, batched scans."""
    if len(ranked) < limit:
        ranked.append((key, entry))
        return
    worst_index = max(range(len(ranked)), key=lambda index: ranked[index][0])
    if key < ranked[worst_index][0]:
        ranked[worst_index] = (key, entry)


_NEGATION = re.compile(r"(?:並不|并不|沒有|没有|不|未|無|无|\b(?:not|never|no)\b\s*)")


def _possible_conflicts(entries: list[MemoryEntry]) -> list[dict[str, object]]:
    """Surface similar statements for human review, never apply a decision."""
    results = []
    texts = [_comparison_text(entry.content) for entry in entries]
    tokens = [_search_tokens(text) for text in texts]
    positive_forms = [_NEGATION.sub("", text).strip() for text in texts]
    for i, first in enumerate(texts):
        for j in range(i + 1, len(texts)):
            if first == texts[j]:
                continue
            if positive_forms[i] and positive_forms[i] == positive_forms[j]:
                reason = "possible_negation"
            else:
                overlap = len(tokens[i] & tokens[j])
                if overlap < 2 or overlap * 2 < len(tokens[i] | tokens[j]):
                    continue
                reason = "overlapping_terms_need_review"
            results.append({
                "entry_ids": [entries[i].memory_id, entries[j].memory_id], "reason": reason,
            })
    return results


class ScopedMemoryService:
    def __init__(
        self,
        path: str | Path,
        *,
        owner_user_id: str,
        clock: Callable[[], datetime] | None = None,
        default_ttl_days: int = 30,
        retention_days: int = 90,
        repository: SQLiteMemoryRepository | None = None,
    ) -> None:
        self.owner_user_id = _required_text(owner_user_id, "owner_user_id", 256)
        self._clock = clock or (lambda: datetime.now(UTC))
        self.default_ttl_days = max(1, min(int(default_ttl_days), 3650))
        self.retention_days = max(1, min(int(retention_days), 3650))
        self.repository = repository or SQLiteMemoryRepository(path)
        self.repository.purge_inactive(
            owner_user_id=self.owner_user_id,
            cutoff=self._now() - timedelta(days=self.retention_days),
        )

    def close(self) -> None:
        self.repository.close()

    def create(
        self,
        *,
        content: str,
        scope_kind: str,
        scope_key: str,
        source_kind: str,
        source_ref: str,
        actor_user_id: str,
        source_session_name: str = "",
        source_character_name: str = "",
        review_status: str = "pending",
        expires_at: datetime | None = None,
        review_reason: str = "",
    ) -> MemoryEntry:
        now = self._now()
        normalized_scope_kind, normalized_scope_key = self._normalize_scope(
            scope_kind,
            scope_key,
        )
        normalized_status = _review_status(review_status, allow_expired=False)
        sanitized_content = _sanitize_content(content)
        sanitized_reason = _sanitize_text(review_reason, _MAX_REASON_BYTES)
        expires = _normalize_datetime(expires_at)
        if expires is None:
            expires = now + timedelta(days=self.default_ttl_days)
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        reviewed_at = (
            now
            if normalized_status != MemoryReviewStatus.PENDING.value
            else None
        )
        entry = MemoryEntry(
            memory_id=f"mem_{uuid4().hex}",
            owner_user_id=self.owner_user_id,
            scope_kind=normalized_scope_kind,
            scope_key=normalized_scope_key,
            content=sanitized_content,
            source_kind=_sanitize_required_text(
                source_kind,
                "source_kind",
                _MAX_SOURCE_BYTES,
            ),
            source_ref=_sanitize_required_text(
                source_ref,
                "source_ref",
                _MAX_SOURCE_BYTES,
            ),
            source_session_name=_optional_name(source_session_name),
            source_character_name=_optional_name(source_character_name),
            actor_user_id=actor,
            review_status=normalized_status,
            review_reason=sanitized_reason,
            reviewed_at=reviewed_at,
            reviewed_by=actor if reviewed_at is not None else "",
            created_at=now,
            updated_at=now,
            expires_at=expires,
            deleted_at=None,
            revision=1,
            content_digest=_content_digest(sanitized_content),
        )
        self.repository.insert(
            entry,
            audit=self._audit(
                entry,
                actor_user_id=actor,
                action="create",
                reason=sanitized_reason,
                before_revision=None,
                after_revision=entry.revision,
            ),
        )
        return entry

    def find_by_source(
        self,
        *,
        scope_kind: str,
        scope_key: str,
        source_kind: str,
        source_ref: str,
        content: str,
    ) -> MemoryEntry | None:
        normalized_kind, normalized_key = self._normalize_scope(
            scope_kind,
            scope_key,
        )
        sanitized_content = _sanitize_content(content)
        return self.repository.find_by_source(
            owner_user_id=self.owner_user_id,
            scope_kind=normalized_kind,
            scope_key=normalized_key,
            source_kind=_sanitize_required_text(
                source_kind,
                "source_kind",
                _MAX_SOURCE_BYTES,
            ),
            source_ref=_sanitize_required_text(
                source_ref,
                "source_ref",
                _MAX_SOURCE_BYTES,
            ),
            content_digest=_content_digest(sanitized_content),
        )

    def get(
        self,
        memory_id: str,
        *,
        include_inactive: bool = False,
    ) -> MemoryEntry:
        entry = self._get_stored(memory_id)
        effective = self._with_effective_status(entry)
        if not include_inactive and (
            effective.deleted_at is not None
            or effective.review_status == MemoryReviewStatus.EXPIRED.value
        ):
            raise KeyError("Memory entry not found")
        return effective

    def list_entries(
        self,
        *,
        scope_kind: str | None = None,
        scope_key: str | None = None,
        review_status: str | None = None,
        include_inactive: bool = False,
        limit: int = 200,
    ) -> list[MemoryEntry]:
        normalized_kind = None
        normalized_key = None
        if scope_kind is not None:
            normalized_kind, normalized_key = self._normalize_scope(
                scope_kind,
                scope_key or self.owner_user_id,
            )
        normalized_status = (
            _review_status(review_status, allow_expired=True)
            if review_status is not None
            else None
        )
        entries = self.repository.list_entries(
            owner_user_id=self.owner_user_id,
            scope_kind=normalized_kind,
            scope_key=normalized_key,
            review_status=(
                None
                if normalized_status == MemoryReviewStatus.EXPIRED.value
                else normalized_status
            ),
            include_deleted=include_inactive,
            limit=limit,
        )
        effective = [self._with_effective_status(entry) for entry in entries]
        if normalized_status == MemoryReviewStatus.EXPIRED.value:
            effective = [
                entry
                for entry in effective
                if entry.review_status == MemoryReviewStatus.EXPIRED.value
            ]
        if not include_inactive:
            effective = [
                entry
                for entry in effective
                if entry.deleted_at is None
                and entry.review_status != MemoryReviewStatus.EXPIRED.value
            ]
        return effective

    def search(
        self,
        query: str,
        *,
        context: MemoryScopeContext,
        max_results: int = 5,
        min_score: float = 0.1,
    ) -> list[MemoryEntry]:
        self._require_owner(context.owner_user_id)
        cleaned_query = _required_text(query, "query", 2048)
        if not 0.0 <= float(min_score) <= 1.0:
            raise ValueError("min_score must be between 0 and 1")
        scopes = self._search_scopes(context)
        now = self._now()
        candidates = self.repository.iter_search_candidates(
            owner_user_id=self.owner_user_id,
            scopes=scopes,
            active_at=now,
        )
        query_tokens = _search_tokens(cleaned_query)
        scope_priority = {scope: index for index, scope in enumerate(scopes)}
        limit = max(1, min(int(max_results), 50))
        scored: list[tuple[tuple[int, float, float, str], MemoryEntry]] = []
        for entry in candidates:
            score = _text_score(entry.content, cleaned_query, query_tokens)
            if score < float(min_score):
                continue
            key = (
                    scope_priority[(entry.scope_kind, entry.scope_key)],
                    -score,
                    -entry.updated_at.timestamp(),
                    entry.memory_id,
            )
            _keep_ranked(scored, key, entry, limit)
        scored.sort(key=lambda item: item[0])
        return [item[1] for item in scored]

    def inspect_context(
        self,
        *,
        context: MemoryScopeContext,
        query: str = "",
        max_results: int = 20,
        max_context_chars: int = 4000,
    ) -> dict[str, object]:
        """Return review-only context facts without changing stored memory."""
        self._require_owner(context.owner_user_id)
        budget = max(1, min(int(max_context_chars), 32 * 1024))
        limit = max(1, min(int(max_results), 100))
        session_name = str(context.session_name or "").strip()
        if not session_name:
            raise PermissionError("Session memory scope is required")
        query_text = _comparison_text(str(query or ""))
        candidates = self.repository.iter_search_candidates(
            owner_user_id=self.owner_user_id,
            scopes=[(
                MemoryScopeKind.SESSION.value,
                _normalized_scope_key(session_name, "session"),
            )],
            active_at=self._now(),
            max_entries=None if query_text else limit,
        )
        tokens = _search_tokens(query_text)
        scored: list[tuple[tuple[float, float, str], MemoryEntry]] = []
        for entry in candidates:
            score = _text_score(_comparison_text(entry.content), query_text, tokens) if query_text else 1.0
            if score >= 0.1:
                key = (-score, -entry.updated_at.timestamp(), entry.memory_id)
                _keep_ranked(scored, key, entry, limit)
        scored.sort(key=lambda item: item[0])
        visible = [item[1] for item in scored]
        duplicate_index: dict[str, list[str]] = {}
        for entry in visible:
            duplicate_index.setdefault(_comparison_text(entry.content), []).append(entry.memory_id)
        used = 0
        context_ids: list[str] = []
        for entry in visible:
            if used + len(entry.content) > budget:
                continue
            context_ids.append(entry.memory_id)
            used += len(entry.content)
        return {
            "entries": visible,
            "duplicate_groups": [group for group in duplicate_index.values() if len(group) > 1],
            "possible_conflicts": _possible_conflicts(visible),
            "context_entry_ids": context_ids,
            "context_characters": used,
            "context_budget_characters": budget,
        }

    def review(
        self,
        memory_id: str,
        *,
        action: str,
        expected_revision: int,
        actor_user_id: str,
        reason: str = "",
        expires_at: datetime | None = None,
        target_scope_kind: str | None = None,
        target_scope_key: str | None = None,
        required_scope_kind: str | None = None,
        required_scope_key: str | None = None,
    ) -> MemoryEntry:
        current = self._get_stored(memory_id)
        self._require_current_scope(
            current,
            required_scope_kind=required_scope_kind,
            required_scope_key=required_scope_key,
        )
        if current.deleted_at is not None:
            raise KeyError("Memory entry not found")
        action_name = str(action or "").strip().lower()
        if action_name == "accept":
            status = MemoryReviewStatus.ACCEPTED.value
        elif action_name == "reject":
            status = MemoryReviewStatus.REJECTED.value
        elif action_name == "snooze":
            status = MemoryReviewStatus.PENDING.value
        elif action_name == "set_expiry":
            status = current.review_status
        else:
            raise ValueError("Unsupported memory review action")
        scope_kind = current.scope_kind
        scope_key = current.scope_key
        if target_scope_kind is not None or target_scope_key is not None:
            scope_kind, scope_key = self._normalize_scope(
                target_scope_kind or current.scope_kind,
                target_scope_key or current.scope_key,
            )
        now = self._now()
        next_expiry = (
            _normalize_datetime(expires_at)
            if expires_at is not None
            else current.expires_at
        )
        if action_name == "accept" and next_expiry is not None and next_expiry <= now:
            raise ValueError("Accepted memory expiry must be in the future")
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        next_entry = replace(
            current,
            scope_kind=scope_kind,
            scope_key=scope_key,
            review_status=status,
            review_reason=sanitized_reason,
            reviewed_at=now,
            reviewed_by=actor,
            updated_at=now,
            expires_at=next_expiry,
            revision=current.revision + 1,
        )
        self.repository.update(
            next_entry,
            expected_revision=expected_revision,
            expected_scope_kind=(required_scope_kind or current.scope_kind),
            expected_scope_key=(required_scope_key or current.scope_key),
            audit=self._audit(
                next_entry,
                actor_user_id=actor,
                action=action_name,
                reason=sanitized_reason,
                before_revision=current.revision,
                after_revision=next_entry.revision,
            ),
        )
        return self._with_effective_status(next_entry)

    def delete(
        self,
        memory_id: str,
        *,
        expected_revision: int,
        actor_user_id: str,
        reason: str = "",
        required_scope_kind: str | None = None,
        required_scope_key: str | None = None,
    ) -> MemoryEntry:
        current = self._get_stored(memory_id)
        self._require_current_scope(
            current,
            required_scope_kind=required_scope_kind,
            required_scope_key=required_scope_key,
        )
        if current.deleted_at is not None:
            if current.revision != int(expected_revision):
                raise MemoryConflictError("Memory revision does not match")
            return current
        now = self._now()
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        next_entry = replace(
            current,
            deleted_at=now,
            updated_at=now,
            revision=current.revision + 1,
        )
        self.repository.update(
            next_entry,
            expected_revision=expected_revision,
            expected_scope_kind=(required_scope_kind or current.scope_kind),
            expected_scope_key=(required_scope_key or current.scope_key),
            audit=self._audit(
                next_entry,
                actor_user_id=actor,
                action="delete",
                reason=sanitized_reason,
                before_revision=current.revision,
                after_revision=next_entry.revision,
            ),
        )
        return next_entry

    @staticmethod
    def _require_current_scope(
        entry: MemoryEntry,
        *,
        required_scope_kind: str | None,
        required_scope_key: str | None,
    ) -> None:
        if required_scope_kind is None and required_scope_key is None:
            return
        if required_scope_kind is None or required_scope_key is None:
            raise ValueError("Both required memory scope fields are required")
        if (
            entry.scope_kind != required_scope_kind
            or entry.scope_key != required_scope_key
        ):
            raise PermissionError("Memory scope changed after authorization")

    def delete_session(
        self,
        session_name: str,
        *,
        actor_user_id: str,
        reason: str = "",
    ) -> int:
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        deleted_at = self._now()
        receipt = self.repository.soft_delete_scope(
            owner_user_id=self.owner_user_id,
            scope_kind=MemoryScopeKind.SESSION.value,
            scope_key=_normalized_scope_key(session_name, "session"),
            deleted_at=deleted_at,
            actor_user_id=actor,
            action="delete_session",
            reason=sanitized_reason,
            audit_created_at=deleted_at,
        )
        return receipt.count

    def delete_character(
        self,
        character_name: str,
        *,
        actor_user_id: str,
        reason: str = "",
    ) -> int:
        return self.delete_character_with_receipt(
            character_name,
            actor_user_id=actor_user_id,
            reason=reason,
        ).count

    def delete_character_with_receipt(
        self,
        character_name: str,
        *,
        actor_user_id: str,
        reason: str = "",
    ) -> MemoryScopeDeletionReceipt:
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        deleted_at = self._now()
        return self.repository.soft_delete_scope(
            owner_user_id=self.owner_user_id,
            scope_kind=MemoryScopeKind.CHARACTER.value,
            scope_key=_normalized_scope_key(character_name, "character"),
            deleted_at=deleted_at,
            actor_user_id=actor,
            action="delete_character",
            reason=sanitized_reason,
            audit_created_at=deleted_at,
        )

    def restore_character_delete(
        self,
        receipt: MemoryScopeDeletionReceipt,
        *,
        actor_user_id: str,
        reason: str = "character deletion rolled back",
    ) -> int:
        if receipt.owner_user_id != self.owner_user_id:
            raise PermissionError("Memory deletion receipt does not match owner")
        if receipt.scope_kind != MemoryScopeKind.CHARACTER.value:
            raise ValueError("Memory deletion receipt is not Character-scoped")
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        return self.repository.restore_soft_deleted_scope(
            receipt,
            restored_at=self._now(),
            actor_user_id=actor,
            action="restore_character_delete",
            reason=sanitized_reason,
        )

    def rename_session(
        self,
        old_name: str,
        new_name: str,
        *,
        actor_user_id: str,
        reason: str = "session renamed",
    ) -> int:
        return self._rename_scope(
            "session",
            old_name,
            new_name,
            actor_user_id=actor_user_id,
            reason=reason,
        )

    def rename_character(
        self,
        old_name: str,
        new_name: str,
        *,
        actor_user_id: str,
        reason: str = "character renamed",
    ) -> int:
        return self._rename_scope(
            "character",
            old_name,
            new_name,
            actor_user_id=actor_user_id,
            reason=reason,
        )

    def list_audit(
        self,
        *,
        memory_id: str | None = None,
        limit: int = 200,
    ) -> list[MemoryAuditEntry]:
        return self.repository.list_audit(
            owner_user_id=self.owner_user_id,
            memory_id=memory_id,
            limit=limit,
        )

    def _search_scopes(
        self,
        context: MemoryScopeContext,
    ) -> list[tuple[str, str]]:
        scopes: list[tuple[str, str]] = []
        if str(context.session_name or "").strip():
            scopes.append(
                (
                    MemoryScopeKind.SESSION.value,
                    _normalized_scope_key(context.session_name, "session"),
                )
            )
        if str(context.character_name or "").strip():
            scopes.append(
                (
                    MemoryScopeKind.CHARACTER.value,
                    _normalized_scope_key(context.character_name, "character"),
                )
            )
        scopes.append((MemoryScopeKind.USER.value, self.owner_user_id))
        return scopes

    def _get_stored(self, memory_id: str) -> MemoryEntry:
        entry = self.repository.get(
            _required_text(memory_id, "memory_id", 128),
            owner_user_id=self.owner_user_id,
        )
        if entry is None:
            raise KeyError("Memory entry not found")
        return entry

    def _rename_scope(
        self,
        scope_kind: str,
        old_name: str,
        new_name: str,
        *,
        actor_user_id: str,
        reason: str,
    ) -> int:
        old_key = _normalized_scope_key(old_name, scope_kind)
        new_key = _normalized_scope_key(new_name, scope_kind)
        actor = _required_text(actor_user_id, "actor_user_id", 256)
        sanitized_reason = _sanitize_text(reason, _MAX_REASON_BYTES)
        updated_at = self._now()
        return self.repository.rename_scope(
            owner_user_id=self.owner_user_id,
            scope_kind=scope_kind,
            old_scope_key=old_key,
            new_scope_key=new_key,
            updated_at=updated_at,
            actor_user_id=actor,
            action=f"rename_{scope_kind}",
            reason=sanitized_reason,
            audit_created_at=updated_at,
        )

    def _normalize_scope(self, scope_kind: str, scope_key: str) -> tuple[str, str]:
        try:
            kind = MemoryScopeKind(str(scope_kind or "").strip().lower()).value
        except ValueError as exc:
            raise ValueError("Unsupported memory scope") from exc
        if kind == MemoryScopeKind.USER.value:
            if str(scope_key or "").strip() != self.owner_user_id:
                raise PermissionError("Memory user scope does not match owner scope")
            return kind, self.owner_user_id
        return kind, _normalized_scope_key(scope_key, kind)

    def _require_owner(self, owner_user_id: str) -> None:
        if str(owner_user_id or "").strip() != self.owner_user_id:
            raise PermissionError("Memory context does not match owner scope")

    def _with_effective_status(self, entry: MemoryEntry) -> MemoryEntry:
        if (
            entry.deleted_at is None
            and entry.expires_at is not None
            and entry.expires_at <= self._now()
        ):
            return replace(entry, review_status=MemoryReviewStatus.EXPIRED.value)
        return entry

    def _audit(
        self,
        entry: MemoryEntry,
        *,
        actor_user_id: str,
        action: str,
        reason: str,
        before_revision: int | None,
        after_revision: int | None,
    ) -> MemoryAuditEntry:
        return MemoryAuditEntry(
            audit_id=f"memaudit_{uuid4().hex}",
            memory_id=entry.memory_id,
            owner_user_id=self.owner_user_id,
            actor_user_id=actor_user_id,
            action=action,
            reason=reason,
            result="success",
            before_revision=before_revision,
            after_revision=after_revision,
            created_at=self._now(),
        )

    def _now(self) -> datetime:
        return _normalize_datetime(self._clock(), required=True)


def _sanitize_content(value: str) -> str:
    cleaned = _required_text(value, "content", _MAX_CONTENT_BYTES)
    sanitized = sanitize_for_persistence(
        cleaned,
        max_string_bytes=_MAX_CONTENT_BYTES,
        preserve_secret_references=False,
    )
    if not isinstance(sanitized, str) or not sanitized.strip():
        raise ValueError("Memory content is empty after sanitization")
    return sanitized.strip()


def _sanitize_text(value: str, max_bytes: int) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned.encode("utf-8")) > max_bytes:
        raise ValueError("Memory metadata exceeds size limit")
    return str(
        sanitize_for_persistence(
            cleaned,
            max_string_bytes=max_bytes,
            preserve_secret_references=False,
        )
        or ""
    ).strip()


def _sanitize_required_text(value: str, name: str, max_bytes: int) -> str:
    cleaned = _required_text(value, name, max_bytes)
    sanitized = _sanitize_text(cleaned, max_bytes)
    if not sanitized:
        raise ValueError(f"{name} is empty after sanitization")
    return sanitized


def _required_text(value: str, name: str, max_bytes: int) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"{name} is required")
    if len(cleaned.encode("utf-8")) > max_bytes:
        raise ValueError(f"{name} exceeds size limit")
    return cleaned


def _optional_name(value: str) -> str:
    cleaned = str(value or "").strip()
    return _normalized_scope_key(cleaned, "name") if cleaned else ""


def _normalized_scope_key(value: str, label: str) -> str:
    raw = _required_text(value, f"{label}_scope_key", 256)
    normalized = normalize_name_token(raw)
    if not normalized:
        raise ValueError(f"{label} scope key is invalid")
    if len(normalized.encode("utf-8")) > 128:
        raise ValueError(f"{label} scope key exceeds size limit")
    return normalized


def _review_status(value: str, *, allow_expired: bool) -> str:
    cleaned = str(value or "").strip().lower()
    allowed = {
        MemoryReviewStatus.PENDING.value,
        MemoryReviewStatus.ACCEPTED.value,
        MemoryReviewStatus.REJECTED.value,
    }
    if allow_expired:
        allowed.add(MemoryReviewStatus.EXPIRED.value)
    if cleaned not in allowed:
        raise ValueError("Unsupported memory review status")
    return cleaned


def _normalize_datetime(
    value: datetime | None,
    *,
    required: bool = False,
) -> datetime | None:
    if value is None:
        if required:
            raise ValueError("Memory timestamp is required")
        return None
    if value.tzinfo is None:
        raise ValueError("Memory timestamp must include a timezone")
    return value.astimezone(UTC)


def _content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _search_tokens(query: str) -> set[str]:
    return {
        token.casefold()
        for token in _QUERY_TOKEN_PATTERN.findall(query)
        if token.strip()
    }


def _text_score(content: str, query: str, query_tokens: set[str]) -> float:
    folded_content = content.casefold()
    if query.casefold() in folded_content:
        return 1.0
    folded_query = query.casefold()
    if _ordered_characters_match(folded_query, folded_content):
        return 0.5
    if not query_tokens:
        return 0.0
    return len(query_tokens & _search_tokens(content)) / len(query_tokens)


def _ordered_characters_match(query: str, content: str) -> bool:
    """Keep CJK partial-match behavior without treating short ASCII as fuzzy text."""
    if len(query) < 2 or query.isascii():
        return False
    position = 0
    for character in query:
        position = content.find(character, position)
        if position < 0:
            return False
        position += 1
    return True


__all__ = ["ScopedMemoryService"]
