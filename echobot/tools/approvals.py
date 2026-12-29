from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .policy import ToolExecutionContext


class ApprovalValidationError(ValueError):
    pass


@dataclass(slots=True)
class ApprovalRequest:
    approval_id: str
    user_id: str
    session_name: str
    run_id: str
    step_id: str
    tool_call_id: str
    tool_name: str
    arguments_sha256: str
    status: str
    created_at: str
    updated_at: str
    approved_by: str = ""
    required_actor_role: str = "operator"
    expires_at: str = ""


_APPROVAL_COLUMNS = (
    "approval_id",
    "user_id",
    "session_name",
    "run_id",
    "step_id",
    "tool_call_id",
    "tool_name",
    "arguments_sha256",
    "status",
    "created_at",
    "updated_at",
    "approved_by",
    "required_actor_role",
    "expires_at",
)
_APPROVAL_SELECT = ", ".join(_APPROVAL_COLUMNS)
_CREATE_APPROVALS_TABLE = """
CREATE TABLE IF NOT EXISTS approval_requests (
    approval_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    session_name TEXT NOT NULL,
    run_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_sha256 TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('pending', 'approved', 'rejected', 'consumed', 'expired')
    ),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    approved_by TEXT NOT NULL DEFAULT '',
    required_actor_role TEXT NOT NULL CHECK (
        required_actor_role IN ('operator', 'admin')
    ),
    expires_at TEXT NOT NULL
)
"""
_ORPHANED_APPROVAL_MARKER = "system:orphaned-session"


class ApprovalRequestStore:
    """Durable store for one-shot approvals without raw tool arguments."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        ttl_seconds: int = 900,
        now_factory: Callable[[], datetime] | None = None,
    ) -> None:
        if int(ttl_seconds) <= 0:
            raise ValueError("Approval TTL must be positive")
        self._path = Path(path) if path is not None else None
        self._ttl_seconds = int(ttl_seconds)
        self._now_factory = now_factory or (lambda: datetime.now(UTC))
        self._database_target = (
            str(self._path)
            if self._path is not None
            else f"file:approval-store-{uuid.uuid4().hex}?mode=memory&cache=shared"
        )
        self._database_is_uri = self._path is None
        self._initialization_lock = threading.Lock()
        self._initialized = False
        self._memory_connection: sqlite3.Connection | None = None

    async def create(
        self,
        *,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
        required_actor_role: str = "operator",
    ) -> ApprovalRequest:
        normalized_actor_role = str(required_actor_role or "").strip().lower()
        if normalized_actor_role not in {"operator", "admin"}:
            raise ValueError("required_actor_role must be operator or admin")
        return await asyncio.to_thread(
            self._create_sync,
            context,
            tool_call_id,
            tool_name,
            arguments_sha256,
            normalized_actor_role,
        )

    async def get(
        self,
        approval_id: str,
        *,
        user_id: str,
    ) -> ApprovalRequest | None:
        normalized_id = str(approval_id or "").strip()
        normalized_user_id = str(user_id or "").strip()
        if not normalized_user_id:
            raise ValueError("user_id is required")
        return await asyncio.to_thread(
            self._get_sync,
            normalized_id,
            normalized_user_id,
        )

    async def pending_count(self, *, user_id: str) -> int:
        """Inspect live requests without creating a store or changing approval state."""
        owner = str(user_id or "").strip()
        if not owner:
            raise ValueError("user_id is required")
        return await asyncio.to_thread(self._pending_count_sync, owner)

    def _pending_count_sync(self, owner: str) -> int:
        if self._path is None:
            if not self._initialized:
                return 0
            connection = self._connect()
        else:
            if not self._path.exists():
                return 0
            connection = sqlite3.connect(self._path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return connection.execute(
                "SELECT COUNT(*) FROM approval_requests "
                "WHERE user_id = ? AND status = 'pending' AND expires_at > ?",
                (owner, _datetime_text(self._now())),
            ).fetchone()[0]
        finally:
            connection.close()

    async def list_requests(
        self,
        *,
        user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        normalized_user_id = str(user_id or "").strip()
        if not normalized_user_id:
            raise ValueError("user_id is required")
        normalized_limit = max(int(limit), 1)
        return await asyncio.to_thread(
            self._list_requests_sync,
            normalized_user_id,
            session_name,
            status,
            normalized_limit,
        )

    async def approve(
        self,
        approval_id: str,
        *,
        actor_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        role = _require_approval_role(actor_role)
        return await asyncio.to_thread(
            self._approve_sync,
            str(approval_id or "").strip(),
            actor_user_id,
            role,
        )

    async def reject(
        self,
        approval_id: str,
        *,
        actor_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        _require_approval_role(actor_role)
        return await asyncio.to_thread(
            self._reject_sync,
            str(approval_id or "").strip(),
            actor_user_id,
        )

    async def invalidate_orphaned(
        self,
        approval_id: str,
        *,
        user_id: str,
    ) -> ApprovalRequest:
        normalized_id = str(approval_id or "").strip()
        normalized_user_id = str(user_id or "").strip()
        if not normalized_user_id:
            raise ValueError("user_id is required")
        return await asyncio.to_thread(
            self._invalidate_orphaned_sync,
            normalized_id,
            normalized_user_id,
        )

    async def consume(
        self,
        approval_id: str,
        *,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
    ) -> ApprovalRequest:
        return await asyncio.to_thread(
            self._consume_sync,
            str(approval_id or "").strip(),
            context,
            tool_call_id,
            tool_name,
            arguments_sha256,
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        with self._initialization_lock:
            if self._memory_connection is not None:
                self._memory_connection.close()
                self._memory_connection = None
            self._initialized = False

    def _create_sync(
        self,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
        required_actor_role: str,
    ) -> ApprovalRequest:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now_value = self._now()
            now = _datetime_text(now_value)
            request = ApprovalRequest(
                approval_id=uuid.uuid4().hex,
                user_id=context.user_id,
                session_name=context.session_name,
                run_id=context.run_id,
                step_id=context.step_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                arguments_sha256=arguments_sha256,
                status="pending",
                created_at=now,
                updated_at=now,
                required_actor_role=required_actor_role,
                expires_at=_datetime_text(
                    now_value + timedelta(seconds=self._ttl_seconds)
                ),
            )
            connection.execute(
                """
                INSERT INTO approval_requests (
                    approval_id, user_id, session_name, run_id, step_id,
                    tool_call_id, tool_name, arguments_sha256, status,
                    created_at, updated_at, approved_by, required_actor_role,
                    expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                self._request_values(request),
            )
            connection.commit()
            return replace(request)
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _get_sync(
        self,
        approval_id: str,
        user_id: str,
    ) -> ApprovalRequest | None:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_due_requests(connection, self._now())
            row = connection.execute(
                f"SELECT {_APPROVAL_SELECT} FROM approval_requests "
                "WHERE approval_id = ? AND user_id = ?",
                (approval_id, user_id),
            ).fetchone()
            connection.commit()
            return self._request_from_row(row) if row is not None else None
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _list_requests_sync(
        self,
        user_id: str,
        session_name: str | None,
        status: str | None,
        limit: int,
    ) -> list[ApprovalRequest]:
        conditions: list[str] = ["user_id = ?"]
        parameters: list[Any] = [user_id]
        if session_name is not None:
            conditions.append("session_name = ?")
            parameters.append(session_name)
        if status is not None:
            conditions.append("status = ?")
            parameters.append(status)

        where_clause = ""
        if conditions:
            where_clause = " WHERE " + " AND ".join(conditions)
        parameters.append(limit)
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._expire_due_requests(connection, self._now())
            rows = connection.execute(
                f"SELECT {_APPROVAL_SELECT} FROM approval_requests"
                f"{where_clause} "
                "ORDER BY updated_at DESC, created_at DESC, approval_id DESC "
                "LIMIT ?",
                parameters,
            ).fetchall()
            connection.commit()
            return [self._request_from_row(row) for row in rows]
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _approve_sync(
        self,
        approval_id: str,
        actor_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now_value = self._now()
            request = self._require_request(connection, approval_id)
            self._require_actor_scope(request, actor_user_id)
            if self._expire_if_needed(connection, request, now_value):
                connection.commit()
                raise ApprovalValidationError("Approval has expired.")
            if request.required_actor_role == "admin" and actor_role != "admin":
                raise ApprovalValidationError("Approval requires an admin actor.")
            self._require_status(request, "pending")

            updated_at = _datetime_text(now_value)
            cursor = connection.execute(
                "UPDATE approval_requests "
                "SET status = 'approved', approved_by = ?, updated_at = ? "
                "WHERE approval_id = ? AND status = 'pending'",
                (actor_user_id, updated_at, request.approval_id),
            )
            self._require_single_update(cursor)
            connection.commit()
            request.status = "approved"
            request.approved_by = actor_user_id
            request.updated_at = updated_at
            return request
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _reject_sync(
        self,
        approval_id: str,
        actor_user_id: str,
    ) -> ApprovalRequest:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now_value = self._now()
            request = self._require_request(connection, approval_id)
            self._require_actor_scope(request, actor_user_id)
            if self._expire_if_needed(connection, request, now_value):
                connection.commit()
                raise ApprovalValidationError("Approval has expired.")
            self._require_status(request, "pending")

            updated_at = _datetime_text(now_value)
            cursor = connection.execute(
                "UPDATE approval_requests "
                "SET status = 'rejected', approved_by = ?, updated_at = ? "
                "WHERE approval_id = ? AND status = 'pending'",
                (actor_user_id, updated_at, request.approval_id),
            )
            self._require_single_update(cursor)
            connection.commit()
            request.status = "rejected"
            request.approved_by = actor_user_id
            request.updated_at = updated_at
            return request
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _invalidate_orphaned_sync(
        self,
        approval_id: str,
        user_id: str,
    ) -> ApprovalRequest:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now_value = self._now()
            request = self._require_request(connection, approval_id)
            self._require_actor_scope(request, user_id)
            if self._expire_if_needed(connection, request, now_value):
                connection.commit()
                raise ApprovalValidationError("Approval has expired.")
            if request.status == "rejected":
                if request.approved_by == _ORPHANED_APPROVAL_MARKER:
                    connection.commit()
                    return request
                raise ApprovalValidationError("Approval is already rejected.")
            if request.status not in {"pending", "approved"}:
                raise ApprovalValidationError(
                    f"Approval is {request.status}, not pending or approved."
                )

            updated_at = _datetime_text(now_value)
            cursor = connection.execute(
                "UPDATE approval_requests "
                "SET status = 'rejected', approved_by = ?, updated_at = ? "
                "WHERE approval_id = ? AND user_id = ? "
                "AND status IN ('pending', 'approved')",
                (
                    _ORPHANED_APPROVAL_MARKER,
                    updated_at,
                    request.approval_id,
                    user_id,
                ),
            )
            self._require_single_update(cursor)
            connection.commit()
            request.status = "rejected"
            request.approved_by = _ORPHANED_APPROVAL_MARKER
            request.updated_at = updated_at
            return request
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _consume_sync(
        self,
        approval_id: str,
        context: ToolExecutionContext,
        tool_call_id: str,
        tool_name: str,
        arguments_sha256: str,
    ) -> ApprovalRequest:
        connection = self._open_connection()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now_value = self._now()
            request = self._require_request(connection, approval_id)
            if self._expire_if_needed(connection, request, now_value):
                connection.commit()
                raise ApprovalValidationError("Approval has expired.")
            self._require_status(request, "approved")
            expected = (
                request.user_id,
                request.session_name,
                request.run_id,
                request.step_id,
                request.tool_call_id,
                request.tool_name,
                request.arguments_sha256,
            )
            actual = (
                context.user_id,
                context.session_name,
                context.run_id,
                context.step_id,
                tool_call_id,
                tool_name,
                arguments_sha256,
            )
            if actual != expected:
                raise ApprovalValidationError(
                    "Approval scope, tool call, or arguments do not match."
                )

            updated_at = _datetime_text(now_value)
            cursor = connection.execute(
                "UPDATE approval_requests "
                "SET status = 'consumed', updated_at = ? "
                "WHERE approval_id = ? AND status = 'approved'",
                (updated_at, request.approval_id),
            )
            self._require_single_update(cursor)
            connection.commit()
            request.status = "consumed"
            request.updated_at = updated_at
            return request
        except BaseException:
            self._rollback(connection)
            raise
        finally:
            self._close_connection(connection)

    def _require_request(
        self,
        connection: sqlite3.Connection,
        approval_id: str,
    ) -> ApprovalRequest:
        row = connection.execute(
            f"SELECT {_APPROVAL_SELECT} FROM approval_requests "
            "WHERE approval_id = ?",
            (approval_id,),
        ).fetchone()
        if row is None:
            raise ApprovalValidationError("Approval request was not found.")
        return self._request_from_row(row)

    @staticmethod
    def _require_actor_scope(
        request: ApprovalRequest,
        actor_user_id: str,
    ) -> None:
        if request.user_id != actor_user_id:
            raise ApprovalValidationError(
                "Approval belongs to a different user scope."
            )

    def _expire_if_needed(
        self,
        connection: sqlite3.Connection,
        request: ApprovalRequest,
        now_value: datetime,
    ) -> bool:
        if request.status in {"consumed", "rejected", "expired"}:
            return request.status == "expired"
        try:
            expires_at = datetime.fromisoformat(request.expires_at)
        except (TypeError, ValueError):
            expires_at = datetime.min.replace(tzinfo=UTC)
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if now_value < expires_at:
            return False
        updated_at = _datetime_text(now_value)
        cursor = connection.execute(
            "UPDATE approval_requests "
            "SET status = 'expired', updated_at = ? "
            "WHERE approval_id = ? AND status = ?",
            (updated_at, request.approval_id, request.status),
        )
        self._require_single_update(cursor)
        request.status = "expired"
        request.updated_at = updated_at
        return True

    @staticmethod
    def _expire_due_requests(
        connection: sqlite3.Connection,
        now_value: datetime,
    ) -> None:
        now = _datetime_text(now_value)
        connection.execute(
            "UPDATE approval_requests "
            "SET status = 'expired', updated_at = ? "
            "WHERE status IN ('pending', 'approved') AND expires_at <= ?",
            (now, now),
        )

    @staticmethod
    def _require_status(request: ApprovalRequest, expected: str) -> None:
        if request.status != expected:
            raise ApprovalValidationError(
                f"Approval is {request.status}, not {expected}."
            )

    def _open_connection(self) -> sqlite3.Connection:
        self._ensure_initialized()
        connection = self._connect()
        try:
            self._configure_connection(connection)
        except BaseException:
            self._close_connection(connection)
            raise
        return connection

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._initialization_lock:
            if self._initialized:
                return
            if self._path is not None:
                self._prepare_database_file()

            connection = self._connect()
            keep_connection = False
            try:
                self._configure_connection(connection)
                connection.execute("BEGIN IMMEDIATE")
                check_result = connection.execute(
                    "PRAGMA quick_check(1)"
                ).fetchone()
                if check_result is None or check_result[0] != "ok":
                    raise sqlite3.DatabaseError(
                        "Approval store failed SQLite integrity checking."
                    )
                connection.execute(_CREATE_APPROVALS_TABLE)
                self._validate_schema(connection)
                connection.commit()
                self._secure_database_files()
                if self._path is None:
                    self._memory_connection = connection
                    keep_connection = True
                self._initialized = True
            except sqlite3.DatabaseError as error:
                self._rollback(connection)
                raise ValueError(
                    "Approval store must be a valid SQLite database."
                ) from error
            finally:
                if not keep_connection:
                    self._close_connection(connection)

    def _prepare_database_file(self) -> None:
        assert self._path is not None
        self._path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(
                self._path,
                os.O_CREAT | os.O_EXCL | os.O_RDWR,
                0o600,
            )
        except FileExistsError:
            pass
        else:
            os.close(descriptor)
        self._secure_database_files()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self._database_target,
            timeout=5.0,
            isolation_level=None,
            uri=self._database_is_uri,
            check_same_thread=False,
        )

    def _configure_connection(self, connection: sqlite3.Connection) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 5000")
        journal_mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
        if (
            self._path is not None
            and (journal_mode is None or str(journal_mode[0]).lower() != "wal")
        ):
            raise sqlite3.DatabaseError("Approval store requires SQLite WAL mode.")
        connection.execute("PRAGMA synchronous=FULL")

    @staticmethod
    def _validate_schema(connection: sqlite3.Connection) -> None:
        columns = tuple(
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(approval_requests)"
            ).fetchall()
        )
        if columns != _APPROVAL_COLUMNS:
            raise sqlite3.DatabaseError(
                "Approval store has an incompatible SQLite schema."
            )

    def _close_connection(self, connection: sqlite3.Connection) -> None:
        try:
            self._secure_database_files()
        finally:
            connection.close()
            self._secure_database_files()

    def _secure_database_files(self) -> None:
        if self._path is None:
            return
        for candidate in (
            self._path,
            Path(f"{self._path}-wal"),
            Path(f"{self._path}-shm"),
        ):
            try:
                candidate.chmod(0o600)
            except FileNotFoundError:
                continue

    @staticmethod
    def _rollback(connection: sqlite3.Connection) -> None:
        if connection.in_transaction:
            connection.rollback()

    @staticmethod
    def _require_single_update(cursor: sqlite3.Cursor) -> None:
        if cursor.rowcount != 1:
            raise ApprovalValidationError("Approval state changed concurrently.")

    @staticmethod
    def _request_values(request: ApprovalRequest) -> tuple[str, ...]:
        return tuple(getattr(request, column) for column in _APPROVAL_COLUMNS)

    @staticmethod
    def _request_from_row(row: sqlite3.Row) -> ApprovalRequest:
        return ApprovalRequest(
            approval_id=str(row["approval_id"]),
            user_id=str(row["user_id"]),
            session_name=str(row["session_name"]),
            run_id=str(row["run_id"]),
            step_id=str(row["step_id"]),
            tool_call_id=str(row["tool_call_id"]),
            tool_name=str(row["tool_name"]),
            arguments_sha256=str(row["arguments_sha256"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            approved_by=str(row["approved_by"]),
            required_actor_role=str(row["required_actor_role"]),
            expires_at=str(row["expires_at"]),
        )

    def _now(self) -> datetime:
        value = self._now_factory()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


def tool_arguments_sha256(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_approval_role(actor_role: str) -> str:
    role = str(actor_role or "").strip().lower()
    if role not in {"operator", "admin"}:
        raise ApprovalValidationError("Operator or admin approval is required.")
    return role


def _datetime_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="seconds")


__all__ = [
    "ApprovalRequest",
    "ApprovalRequestStore",
    "ApprovalValidationError",
    "tool_arguments_sha256",
]
