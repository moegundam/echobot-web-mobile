from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar


SCHEMA_VERSION = 1
T = TypeVar("T")


class SqliteDurableRunDatabase:
    """Small transactional SQLite boundary used by DurableRunStore."""

    def __init__(self, path: str | Path | None) -> None:
        self.path = Path(path) if path is not None else None
        self._memory_connection: sqlite3.Connection | None = None
        self._memory_lock = threading.RLock()
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def read(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        return self._run(operation, write=False)

    def write(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        return self._run(operation, write=True)

    def close(self) -> None:
        with self._memory_lock:
            if self._memory_connection is not None:
                self._memory_connection.close()
                self._memory_connection = None

    def _run(
        self,
        operation: Callable[[sqlite3.Connection], T],
        *,
        write: bool,
    ) -> T:
        lock = self._memory_lock if self.path is None else _NullLock()
        with lock:
            connection = self._connection()
            should_close = self.path is not None
            try:
                connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                result = operation(connection)
                connection.commit()
                return result
            except Exception:
                connection.rollback()
                raise
            finally:
                if should_close:
                    connection.close()
                self._harden_permissions()

    def _initialize(self) -> None:
        connection = self._connection()
        should_close = self.path is not None
        try:
            existing = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not existing:
                connection.executescript(_SCHEMA_SQL)
                connection.execute(
                    "INSERT INTO durable_run_schema(version) VALUES (?)",
                    (SCHEMA_VERSION,),
                )
                connection.commit()
            else:
                if "durable_run_schema" not in existing:
                    raise ValueError("Unrecognized durable-run database schema")
                row = connection.execute(
                    "SELECT version FROM durable_run_schema"
                ).fetchone()
                if row is None or int(row[0]) != SCHEMA_VERSION:
                    raise ValueError("Unsupported durable-run database version")
                required = {"durable_runs", "durable_run_steps"}
                if not required.issubset(existing):
                    raise ValueError("Incomplete durable-run database schema")
        finally:
            if should_close:
                connection.close()
            self._harden_permissions()

    def _connection(self) -> sqlite3.Connection:
        if self.path is None:
            if self._memory_connection is None:
                self._memory_connection = sqlite3.connect(
                    ":memory:",
                    check_same_thread=False,
                    isolation_level=None,
                )
                self._configure(self._memory_connection, use_wal=False)
            return self._memory_connection

        connection = sqlite3.connect(
            self.path,
            timeout=5.0,
            isolation_level=None,
        )
        self._configure(connection, use_wal=True)
        return connection

    @staticmethod
    def _configure(
        connection: sqlite3.Connection,
        *,
        use_wal: bool,
    ) -> None:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        if use_wal:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")

    def _harden_permissions(self) -> None:
        if self.path is None:
            return
        for candidate in (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
        ):
            try:
                candidate.chmod(0o600)
            except FileNotFoundError:
                continue


class _NullLock:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *_args: object) -> None:
        return None


_SCHEMA_SQL = """
CREATE TABLE durable_run_schema (
    version INTEGER NOT NULL
);

CREATE TABLE durable_runs (
    run_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL,
    session_name TEXT NOT NULL,
    status TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL,
    idempotency_results_json TEXT NOT NULL,
    current_step_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    error TEXT NOT NULL,
    resume_count INTEGER NOT NULL,
    revision INTEGER NOT NULL,
    lease_token TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX durable_runs_owner_updated
    ON durable_runs(owner_user_id, updated_at DESC);
CREATE INDEX durable_runs_owner_session
    ON durable_runs(owner_user_id, session_name, updated_at DESC);

CREATE TABLE durable_run_steps (
    run_id TEXT NOT NULL REFERENCES durable_runs(run_id) ON DELETE CASCADE,
    step_index INTEGER NOT NULL,
    step_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    envelope_digest TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    requires_approval INTEGER NOT NULL,
    approval_id TEXT NOT NULL,
    side_effect INTEGER NOT NULL,
    status TEXT NOT NULL,
    effect_state TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    result_json TEXT NOT NULL,
    error TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    replayed INTEGER NOT NULL,
    reconciled INTEGER NOT NULL,
    PRIMARY KEY(run_id, step_id),
    UNIQUE(run_id, step_index)
);

CREATE UNIQUE INDEX durable_run_step_idempotency
    ON durable_run_steps(run_id, idempotency_key)
    WHERE idempotency_key <> '';
"""


__all__ = ["SqliteDurableRunDatabase"]
