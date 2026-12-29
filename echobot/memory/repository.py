from __future__ import annotations

import os
import sqlite3
import stat
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from threading import RLock
from collections.abc import Iterator
from typing import Any

from .models import (
    MemoryAuditEntry,
    MemoryConflictError,
    MemoryEntry,
    MemoryScopeDeletionReceipt,
)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_entries (
    memory_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('user', 'session', 'character')),
    scope_key TEXT NOT NULL,
    content TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    source_session_name TEXT NOT NULL,
    source_character_name TEXT NOT NULL,
    actor_user_id TEXT NOT NULL,
    review_status TEXT NOT NULL CHECK (review_status IN ('pending', 'accepted', 'rejected')),
    review_reason TEXT NOT NULL,
    reviewed_at TEXT,
    reviewed_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    deleted_at TEXT,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    content_digest TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_scope
    ON memory_entries(owner_user_id, scope_kind, scope_key, review_status);
CREATE INDEX IF NOT EXISTS idx_memory_active
    ON memory_entries(owner_user_id, deleted_at, expires_at, updated_at);
CREATE INDEX IF NOT EXISTS idx_memory_search
    ON memory_entries(
        owner_user_id, review_status, deleted_at,
        scope_kind, scope_key, expires_at, updated_at DESC
    );
CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_source_dedupe
    ON memory_entries(
        owner_user_id, scope_kind, scope_key,
        source_kind, source_ref, content_digest
    );

CREATE TABLE IF NOT EXISTS memory_audit (
    audit_id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    actor_user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    reason TEXT NOT NULL,
    result TEXT NOT NULL,
    before_revision INTEGER,
    after_revision INTEGER,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_audit_target
    ON memory_audit(owner_user_id, memory_id, created_at DESC);
"""

class SQLiteMemoryRepository:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        _prepare_database_path(self.path)
        self._lock = RLock()
        self._connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            timeout=5.0,
        )
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA busy_timeout=5000")
            self._connection.executescript(_SCHEMA)
            _secure_sqlite_files(self.path)

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def insert(self, entry: MemoryEntry, *, audit: MemoryAuditEntry) -> None:
        values = _entry_values(entry)
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO memory_entries (
                    memory_id, owner_user_id, scope_kind, scope_key, content,
                    source_kind, source_ref, source_session_name,
                    source_character_name, actor_user_id, review_status,
                    review_reason, reviewed_at, reviewed_by, created_at,
                    updated_at, expires_at, deleted_at, revision, content_digest
                ) VALUES (
                    :memory_id, :owner_user_id, :scope_kind, :scope_key, :content,
                    :source_kind, :source_ref, :source_session_name,
                    :source_character_name, :actor_user_id, :review_status,
                    :review_reason, :reviewed_at, :reviewed_by, :created_at,
                    :updated_at, :expires_at, :deleted_at, :revision, :content_digest
                )
                """,
                values,
            )
            self._insert_audit(connection, audit)

    def get(self, memory_id: str, *, owner_user_id: str) -> MemoryEntry | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM memory_entries WHERE memory_id = ? AND owner_user_id = ?",
                (memory_id, owner_user_id),
            ).fetchone()
        return _entry_from_row(row) if row is not None else None

    def find_by_source(
        self,
        *,
        owner_user_id: str,
        scope_kind: str,
        scope_key: str,
        source_kind: str,
        source_ref: str,
        content_digest: str,
    ) -> MemoryEntry | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT * FROM memory_entries
                WHERE owner_user_id = ?
                  AND scope_kind = ?
                  AND scope_key = ?
                  AND source_kind = ?
                  AND source_ref = ?
                  AND content_digest = ?
                """,
                (
                    owner_user_id,
                    scope_kind,
                    scope_key,
                    source_kind,
                    source_ref,
                    content_digest,
                ),
            ).fetchone()
        return _entry_from_row(row) if row is not None else None

    def list_entries(
        self,
        *,
        owner_user_id: str,
        scope_kind: str | None = None,
        scope_key: str | None = None,
        review_status: str | None = None,
        include_deleted: bool = False,
        limit: int = 200,
    ) -> list[MemoryEntry]:
        clauses = ["owner_user_id = ?"]
        values: list[Any] = [owner_user_id]
        if scope_kind is not None:
            clauses.append("scope_kind = ?")
            values.append(scope_kind)
        if scope_key is not None:
            clauses.append("scope_key = ?")
            values.append(scope_key)
        if review_status is not None:
            clauses.append("review_status = ?")
            values.append(review_status)
        if not include_deleted:
            clauses.append("deleted_at IS NULL")
        values.append(max(1, min(int(limit), 1000)))
        query = (
            "SELECT * FROM memory_entries WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC, memory_id ASC LIMIT ?"
        )
        with self._lock:
            rows = self._connection.execute(query, values).fetchall()
        return [_entry_from_row(row) for row in rows]

    def list_search_candidates(
        self,
        *,
        owner_user_id: str,
        scopes: list[tuple[str, str]],
        active_at: datetime,
        limit: int = 1000,
    ) -> list[MemoryEntry]:
        return list(self.iter_search_candidates(
            owner_user_id=owner_user_id,
            scopes=scopes,
            active_at=active_at,
            batch_size=limit,
            max_entries=limit,
        ))

    def iter_search_candidates(
        self,
        *,
        owner_user_id: str,
        scopes: list[tuple[str, str]],
        active_at: datetime,
        batch_size: int = 500,
        max_entries: int | None = None,
    ) -> Iterator[MemoryEntry]:
        """Yield all active accepted candidates in bounded database batches."""
        if not scopes:
            return
        scope_clauses = []
        values: list[Any] = [owner_user_id, _datetime_to_text(active_at)]
        for scope_kind, scope_key in scopes:
            scope_clauses.append("(scope_kind = ? AND scope_key = ?)")
            values.extend([scope_kind, scope_key])
        batch_limit = max(1, min(int(batch_size), 1000))
        remaining = None if max_entries is None else max(0, int(max_entries))
        cursor_updated: str | None = None
        cursor_id: str | None = None
        base_values = tuple(values)
        while remaining is None or remaining > 0:
            page_limit = batch_limit if remaining is None else min(batch_limit, remaining)
            cursor_clause = ""
            page_values = list(base_values)
            if cursor_updated is not None and cursor_id is not None:
                cursor_clause = """
                AND (updated_at < ? OR (updated_at = ? AND memory_id > ?))
                """
                page_values.extend([cursor_updated, cursor_updated, cursor_id])
            page_values.append(page_limit)
            sql = f"""
                SELECT * FROM memory_entries
                WHERE owner_user_id = ?
                  AND review_status = 'accepted'
                  AND deleted_at IS NULL
                  AND (expires_at IS NULL OR expires_at > ?)
                  AND ({' OR '.join(scope_clauses)})
                  {cursor_clause}
                ORDER BY updated_at DESC, memory_id ASC
                LIMIT ?
            """
            with self._lock:
                rows = self._connection.execute(sql, page_values).fetchall()
            if not rows:
                return
            for row in rows:
                entry = _entry_from_row(row)
                yield entry
                if remaining is not None:
                    remaining -= 1
            cursor_updated = str(rows[-1]["updated_at"])
            cursor_id = str(rows[-1]["memory_id"])

    def update(
        self,
        entry: MemoryEntry,
        *,
        expected_revision: int,
        expected_scope_kind: str,
        expected_scope_key: str,
        audit: MemoryAuditEntry,
    ) -> None:
        values = _entry_values(entry)
        values["expected_revision"] = int(expected_revision)
        values["expected_scope_kind"] = str(expected_scope_kind)
        values["expected_scope_key"] = str(expected_scope_key)
        try:
            with self._transaction() as connection:
                cursor = connection.execute(
                    """
                    UPDATE memory_entries SET
                        scope_kind = :scope_kind,
                        scope_key = :scope_key,
                        content = :content,
                        review_status = :review_status,
                        review_reason = :review_reason,
                        reviewed_at = :reviewed_at,
                        reviewed_by = :reviewed_by,
                        updated_at = :updated_at,
                        expires_at = :expires_at,
                        deleted_at = :deleted_at,
                        revision = :revision,
                        content_digest = :content_digest
                    WHERE memory_id = :memory_id
                      AND owner_user_id = :owner_user_id
                      AND revision = :expected_revision
                      AND scope_kind = :expected_scope_kind
                      AND scope_key = :expected_scope_key
                    """,
                    values,
                )
                if cursor.rowcount != 1:
                    raise MemoryConflictError("Memory revision does not match")
                self._insert_audit(connection, audit)
        except sqlite3.IntegrityError as exc:
            raise MemoryConflictError(
                "Memory update conflicts with an existing entry"
            ) from exc

    def soft_delete_scope(
        self,
        *,
        owner_user_id: str,
        scope_kind: str,
        scope_key: str,
        deleted_at: datetime,
        actor_user_id: str,
        action: str,
        reason: str,
        audit_created_at: datetime,
    ) -> MemoryScopeDeletionReceipt:
        deleted_at_text = _datetime_to_text(deleted_at)
        where_sql = (
            "owner_user_id = ? AND scope_kind = ? AND scope_key = ? "
            "AND deleted_at IS NULL"
        )
        where_values = (owner_user_id, scope_kind, scope_key)
        with self._transaction() as connection:
            count = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM memory_entries WHERE {where_sql}",
                    where_values,
                ).fetchone()[0]
            )
            if count:
                self._insert_scope_audit_rows(
                    connection,
                    where_sql=where_sql,
                    where_values=where_values,
                    actor_user_id=actor_user_id,
                    action=action,
                    reason=reason,
                    created_at=audit_created_at,
                )
                cursor = connection.execute(
                    f"""
                    UPDATE memory_entries SET
                        deleted_at = ?, updated_at = ?, revision = revision + 1
                    WHERE {where_sql}
                    """,
                    (deleted_at_text, deleted_at_text, *where_values),
                )
                if cursor.rowcount != count:
                    raise MemoryConflictError("Memory scope changed during deletion")
        return MemoryScopeDeletionReceipt(
            owner_user_id=owner_user_id,
            scope_kind=scope_kind,
            scope_key=scope_key,
            deleted_at=deleted_at,
            count=count,
        )

    def restore_soft_deleted_scope(
        self,
        receipt: MemoryScopeDeletionReceipt,
        *,
        restored_at: datetime,
        actor_user_id: str,
        action: str,
        reason: str,
    ) -> int:
        deleted_at_text = _datetime_to_text(receipt.deleted_at)
        restored_at_text = _datetime_to_text(restored_at)
        where_sql = (
            "owner_user_id = ? AND scope_kind = ? AND scope_key = ? "
            "AND deleted_at = ?"
        )
        where_values = (
            receipt.owner_user_id,
            receipt.scope_kind,
            receipt.scope_key,
            deleted_at_text,
        )
        with self._transaction() as connection:
            count = int(
                connection.execute(
                    f"SELECT COUNT(*) FROM memory_entries WHERE {where_sql}",
                    where_values,
                ).fetchone()[0]
            )
            if count != receipt.count:
                raise MemoryConflictError(
                    "Memory scope changed after lifecycle deletion",
                )
            if count:
                self._insert_scope_audit_rows(
                    connection,
                    where_sql=where_sql,
                    where_values=where_values,
                    actor_user_id=actor_user_id,
                    action=action,
                    reason=reason,
                    created_at=restored_at,
                )
                cursor = connection.execute(
                    f"""
                    UPDATE memory_entries SET
                        deleted_at = NULL, updated_at = ?, revision = revision + 1
                    WHERE {where_sql}
                    """,
                    (restored_at_text, *where_values),
                )
                if cursor.rowcount != count:
                    raise MemoryConflictError("Memory scope restore was incomplete")
        return count

    def rename_scope(
        self,
        *,
        owner_user_id: str,
        scope_kind: str,
        old_scope_key: str,
        new_scope_key: str,
        updated_at: datetime,
        actor_user_id: str,
        action: str,
        reason: str,
        audit_created_at: datetime,
    ) -> int:
        if old_scope_key == new_scope_key:
            return 0
        updated_at_text = _datetime_to_text(updated_at)
        where_sql = "owner_user_id = ? AND scope_kind = ? AND scope_key = ?"
        where_values = (owner_user_id, scope_kind, old_scope_key)
        try:
            with self._transaction() as connection:
                count = int(
                    connection.execute(
                        f"SELECT COUNT(*) FROM memory_entries WHERE {where_sql}",
                        where_values,
                    ).fetchone()[0]
                )
                if not count:
                    return 0
                self._insert_scope_audit_rows(
                    connection,
                    where_sql=where_sql,
                    where_values=where_values,
                    actor_user_id=actor_user_id,
                    action=action,
                    reason=reason,
                    created_at=audit_created_at,
                )
                cursor = connection.execute(
                    f"""
                    UPDATE memory_entries SET
                        scope_key = ?,
                        source_session_name = CASE
                            WHEN ? = 'session' AND source_session_name = ? THEN ?
                            ELSE source_session_name
                        END,
                        source_character_name = CASE
                            WHEN ? = 'character' AND source_character_name = ? THEN ?
                            ELSE source_character_name
                        END,
                        updated_at = ?,
                        revision = revision + 1
                    WHERE {where_sql}
                    """,
                    (
                        new_scope_key,
                        scope_kind,
                        old_scope_key,
                        new_scope_key,
                        scope_kind,
                        old_scope_key,
                        new_scope_key,
                        updated_at_text,
                        *where_values,
                    ),
                )
                if cursor.rowcount != count:
                    raise MemoryConflictError("Memory scope rename was incomplete")
        except sqlite3.IntegrityError as exc:
            raise MemoryConflictError(
                "Memory scope rename conflicts with an existing entry",
            ) from exc
        return count

    def purge_inactive(
        self,
        *,
        owner_user_id: str,
        cutoff: datetime,
    ) -> int:
        cutoff_text = _datetime_to_text(cutoff)
        with self._transaction() as connection:
            inactive_memory_predicate = """
                owner_user_id = ?
                AND (
                    (deleted_at IS NOT NULL AND deleted_at < ?)
                    OR (expires_at IS NOT NULL AND expires_at < ?)
                )
            """
            # Audit history is retained for every live row. Only remove audit
            # records in the same transaction as their physical memory purge.
            connection.execute(
                f"""
                DELETE FROM memory_audit
                WHERE owner_user_id = ?
                  AND memory_id IN (
                      SELECT memory_id
                      FROM memory_entries
                      WHERE {inactive_memory_predicate}
                  )
                """,
                (owner_user_id, owner_user_id, cutoff_text, cutoff_text),
            )
            cursor = connection.execute(
                f"""
                DELETE FROM memory_entries
                WHERE {inactive_memory_predicate}
                """,
                (owner_user_id, cutoff_text, cutoff_text),
            )
        return max(int(cursor.rowcount), 0)

    def list_audit(
        self,
        *,
        owner_user_id: str,
        memory_id: str | None = None,
        limit: int = 200,
    ) -> list[MemoryAuditEntry]:
        clauses = ["owner_user_id = ?"]
        values: list[Any] = [owner_user_id]
        if memory_id is not None:
            clauses.append("memory_id = ?")
            values.append(memory_id)
        values.append(max(1, min(int(limit), 500)))
        query = (
            "SELECT * FROM memory_audit WHERE "
            + " AND ".join(clauses)
            + " ORDER BY created_at DESC, audit_id DESC LIMIT ?"
        )
        with self._lock:
            rows = self._connection.execute(query, values).fetchall()
        return [_audit_from_row(row) for row in rows]

    @staticmethod
    def _insert_audit(
        connection: sqlite3.Connection,
        audit: MemoryAuditEntry,
    ) -> None:
        values = asdict(audit)
        values["created_at"] = _datetime_to_text(audit.created_at)
        connection.execute(
            """
            INSERT INTO memory_audit (
                audit_id, memory_id, owner_user_id, actor_user_id, action,
                reason, result, before_revision, after_revision, created_at
            ) VALUES (
                :audit_id, :memory_id, :owner_user_id, :actor_user_id, :action,
                :reason, :result, :before_revision, :after_revision, :created_at
            )
            """,
            values,
        )

    @staticmethod
    def _insert_scope_audit_rows(
        connection: sqlite3.Connection,
        *,
        where_sql: str,
        where_values: tuple[Any, ...],
        actor_user_id: str,
        action: str,
        reason: str,
        created_at: datetime,
    ) -> None:
        connection.execute(
            f"""
            INSERT INTO memory_audit (
                audit_id, memory_id, owner_user_id, actor_user_id, action,
                reason, result, before_revision, after_revision, created_at
            )
            SELECT
                'memaudit_' || lower(hex(randomblob(16))),
                memory_id,
                owner_user_id,
                ?,
                ?,
                ?,
                'success',
                revision,
                revision + 1,
                ?
            FROM memory_entries
            WHERE {where_sql}
            """,
            (
                actor_user_id,
                action,
                reason,
                _datetime_to_text(created_at),
                *where_values,
            ),
        )

    def _transaction(self) -> _SQLiteTransaction:
        return _SQLiteTransaction(self._connection, self._lock)


class _SQLiteTransaction:
    def __init__(self, connection: sqlite3.Connection, lock: RLock) -> None:
        self._connection = connection
        self._lock = lock

    def __enter__(self) -> sqlite3.Connection:
        self._lock.acquire()
        try:
            self._connection.execute("BEGIN IMMEDIATE")
        except BaseException:
            self._lock.release()
            raise
        return self._connection

    def __exit__(self, exc_type, exc, traceback) -> bool:
        try:
            if exc_type is not None:
                self._connection.execute("ROLLBACK")
                return False
            try:
                self._connection.execute("COMMIT")
            except BaseException as commit_error:
                try:
                    self._connection.execute("ROLLBACK")
                except BaseException:
                    raise RuntimeError(
                        "SQLite commit failed and rollback was incomplete",
                    ) from commit_error
                raise
        finally:
            self._lock.release()
        return False


def _entry_values(entry: MemoryEntry) -> dict[str, Any]:
    values = asdict(entry)
    for key in ("reviewed_at", "created_at", "updated_at", "expires_at", "deleted_at"):
        values[key] = _datetime_to_text(values[key])
    return values


def _entry_from_row(row: sqlite3.Row) -> MemoryEntry:
    return MemoryEntry(
        memory_id=str(row["memory_id"]),
        owner_user_id=str(row["owner_user_id"]),
        scope_kind=str(row["scope_kind"]),
        scope_key=str(row["scope_key"]),
        content=str(row["content"]),
        source_kind=str(row["source_kind"]),
        source_ref=str(row["source_ref"]),
        source_session_name=str(row["source_session_name"]),
        source_character_name=str(row["source_character_name"]),
        actor_user_id=str(row["actor_user_id"]),
        review_status=str(row["review_status"]),
        review_reason=str(row["review_reason"]),
        reviewed_at=_datetime_from_text(row["reviewed_at"]),
        reviewed_by=str(row["reviewed_by"]),
        created_at=_datetime_from_text(row["created_at"], required=True),
        updated_at=_datetime_from_text(row["updated_at"], required=True),
        expires_at=_datetime_from_text(row["expires_at"]),
        deleted_at=_datetime_from_text(row["deleted_at"]),
        revision=int(row["revision"]),
        content_digest=str(row["content_digest"]),
    )


def _audit_from_row(row: sqlite3.Row) -> MemoryAuditEntry:
    return MemoryAuditEntry(
        audit_id=str(row["audit_id"]),
        memory_id=str(row["memory_id"]),
        owner_user_id=str(row["owner_user_id"]),
        actor_user_id=str(row["actor_user_id"]),
        action=str(row["action"]),
        reason=str(row["reason"]),
        result=str(row["result"]),
        before_revision=(
            int(row["before_revision"])
            if row["before_revision"] is not None
            else None
        ),
        after_revision=(
            int(row["after_revision"])
            if row["after_revision"] is not None
            else None
        ),
        created_at=_datetime_from_text(row["created_at"], required=True),
    )


def _datetime_to_text(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _datetime_from_text(
    value: str | None,
    *,
    required: bool = False,
) -> datetime | None:
    if value is None:
        if required:
            raise RuntimeError("Required memory timestamp is missing")
        return None
    return datetime.fromisoformat(str(value))


def _prepare_database_path(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(path.parent, 0o700)
    if path.is_symlink():
        raise ValueError("Memory database path cannot be a symlink")

    flags = os.O_RDWR | os.O_CREAT
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    descriptor = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Memory database path must be a regular file")
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
    finally:
        os.close(descriptor)


def _secure_sqlite_files(path: Path) -> None:
    if os.name != "posix":
        return
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            os.chmod(candidate, 0o600)


__all__ = ["SQLiteMemoryRepository"]
