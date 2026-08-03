from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .durable_run_codec import DurableRunCodec
from .durable_run_models import (
    DurableAgentRun,
    DurableRunLeaseConflict,
    DurableRunStep,
    JsonValue,
    bounded_mapping,
    canonical_json,
    require_step,
    validate_run_integrity,
)


class DurableRunOperations:
    """Synchronous run, lease, query, and retention SQL operations."""

    def __init__(
        self,
        *,
        max_runs: int,
        lease_seconds: int,
        codec: DurableRunCodec,
    ) -> None:
        self._max_runs = max_runs
        self._lease_seconds = lease_seconds
        self.codec = codec

    def create(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        owner_user_id: str,
        session_name: str,
        steps: list[DurableRunStep],
        metadata: dict[str, JsonValue],
    ) -> DurableAgentRun:
        existing = connection.execute(
            "SELECT 1 FROM durable_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if existing is not None:
            raise ValueError(f"Duplicate run id: {run_id}")
        self.make_capacity(connection, owner_user_id)
        now = now_text()
        connection.execute(
            """
            INSERT INTO durable_runs(
                run_id, owner_user_id, session_name, status, metadata_json,
                checkpoint_json, idempotency_results_json, current_step_id,
                created_at, updated_at, started_at, finished_at, error,
                resume_count, revision, lease_token, lease_expires_at
            ) VALUES (?, ?, ?, 'pending', ?, '{}', '{}', '', ?, ?, '', '', '',
                      0, 1, '', '')
            """,
            (
                run_id,
                owner_user_id,
                session_name,
                canonical_json(metadata),
                now,
                now,
            ),
        )
        for index, step in enumerate(steps):
            connection.execute(
                """
                INSERT INTO durable_run_steps(
                    run_id, step_index, step_id, kind, payload_json,
                    envelope_digest, idempotency_key, requires_approval,
                    approval_id, side_effect, status, effect_state, attempts,
                    result_json, error, started_at, finished_at, updated_at,
                    replayed, reconciled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 'none', 0,
                          'null', '', '', '', '', 0, 0)
                """,
                (
                    run_id,
                    index,
                    step.step_id,
                    step.kind,
                    canonical_json(step.payload),
                    step.envelope_digest,
                    step.idempotency_key,
                    int(step.requires_approval),
                    step.approval_id,
                    int(step.side_effect),
                ),
            )
        return self.require_run(connection, run_id, owner_user_id)

    def claim(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        row = self.require_run_row(connection, run_id, owner_user_id)
        now = utc_now()
        if row["lease_token"]:
            expires_at = parse_datetime(row["lease_expires_at"])
            if expires_at <= now:
                self.recover_expired(connection, row, now)
                row = self.require_run_row(connection, run_id, owner_user_id)
            elif row["lease_token"] != lease_token:
                raise DurableRunLeaseConflict(
                    f"Run is already leased: {run_id}"
                )
            else:
                return self.codec.run_from_row(connection, row)
        run = self.codec.run_from_row(connection, row)
        if run.status in {"completed", "unconfirmed"}:
            return run
        started_at = run.started_at or datetime_text(now)
        resume_count = run.resume_count + int(
            run.status in {"failed", "interrupted", "waiting_for_approval"}
        )
        connection.execute(
            """
            UPDATE durable_runs
            SET status = 'running', error = '', finished_at = '',
                started_at = ?, updated_at = ?, resume_count = ?,
                revision = revision + 1, lease_token = ?, lease_expires_at = ?
            WHERE run_id = ? AND owner_user_id = ?
            """,
            (
                started_at,
                datetime_text(now),
                resume_count,
                lease_token,
                datetime_text(now + timedelta(seconds=self._lease_seconds)),
                run_id,
                owner_user_id,
            ),
        )
        return self.require_run(connection, run_id, owner_user_id)

    def renew(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> None:
        now = utc_now()
        self.require_claimed_row(
            connection,
            run_id,
            owner_user_id,
            lease_token,
        )
        cursor = connection.execute(
            """
            UPDATE durable_runs
            SET lease_expires_at = ?, updated_at = ?, revision = revision + 1
            WHERE run_id = ? AND owner_user_id = ? AND lease_token = ?
            """,
            (
                datetime_text(now + timedelta(seconds=self._lease_seconds)),
                datetime_text(now),
                run_id,
                owner_user_id,
                lease_token,
            ),
        )
        if cursor.rowcount != 1:
            raise DurableRunLeaseConflict("Run lease is no longer owned")

    def mark_completed(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        self.require_claimed_row(
            connection,
            run_id,
            owner_user_id,
            lease_token,
        )
        now = now_text()
        connection.execute(
            """
            UPDATE durable_runs
            SET status = 'completed', error = '', finished_at = ?,
                updated_at = ?, revision = revision + 1,
                lease_token = '', lease_expires_at = ''
            WHERE run_id = ?
            """,
            (now, now, run_id),
        )
        return self.require_run(connection, run_id, owner_user_id)

    def interrupt(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
        *,
        allow_expired: bool = False,
    ) -> DurableAgentRun:
        if allow_expired:
            claimed = self.require_run_row(connection, run_id, owner_user_id)
            if not lease_token or claimed["lease_token"] != lease_token:
                raise DurableRunLeaseConflict(
                    "Run lease is not owned by this executor"
                )
        else:
            self.require_claimed_row(
                connection,
                run_id,
                owner_user_id,
                lease_token,
            )
        row = connection.execute(
            """
            SELECT * FROM durable_run_steps
            WHERE run_id = ? AND status = 'running'
            ORDER BY step_index LIMIT 1
            """,
            (run_id,),
        ).fetchone()
        now = now_text()
        unconfirmed = bool(
            row is not None
            and row["side_effect"]
            and row["effect_state"] == "in_flight"
        )
        if row is not None:
            connection.execute(
                """
                UPDATE durable_run_steps
                SET status = ?, effect_state = ?, error = ?, updated_at = ?
                WHERE run_id = ? AND step_id = ?
                """,
                (
                    "unconfirmed" if unconfirmed else "interrupted",
                    "unconfirmed" if unconfirmed else "none",
                    (
                        "Side effect outcome is unknown after interruption."
                        if unconfirmed
                        else "Step was interrupted."
                    ),
                    now,
                    run_id,
                    row["step_id"],
                ),
            )
        connection.execute(
            """
            UPDATE durable_runs
            SET status = ?, error = ?, updated_at = ?, revision = revision + 1,
                lease_token = '', lease_expires_at = ''
            WHERE run_id = ?
            """,
            (
                "unconfirmed" if unconfirmed else "interrupted",
                (
                    "A side effect requires explicit reconciliation."
                    if unconfirmed
                    else "Run was interrupted."
                ),
                now,
                run_id,
            ),
        )
        return self.require_run(connection, run_id, owner_user_id)

    def recover_expired(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        _now: datetime,
    ) -> None:
        self.interrupt(
            connection,
            str(row["run_id"]),
            str(row["owner_user_id"]),
            str(row["lease_token"]),
            allow_expired=True,
        )

    def reconcile(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        step_id: str,
        owner_user_id: str,
        resolution: str,
        result: JsonValue,
    ) -> DurableAgentRun:
        row = self.require_run_row(connection, run_id, owner_user_id)
        if row["lease_token"] and parse_datetime(row["lease_expires_at"]) > utc_now():
            raise DurableRunLeaseConflict("Active run cannot be reconciled")
        run = self.codec.run_from_row(connection, row)
        validate_run_integrity(run)
        step = require_step(run, step_id)
        if step.status != "unconfirmed":
            raise ValueError("Only an unconfirmed step may be reconciled")
        now = now_text()
        if resolution == "completed":
            idempotency_results = dict(run.idempotency_results)
            if step.idempotency_key:
                idempotency_results[step.idempotency_key] = result
                idempotency_results = bounded_mapping(
                    idempotency_results,
                    field_name="idempotency_results",
                )
            connection.execute(
                """
                UPDATE durable_run_steps
                SET status = 'completed', effect_state = 'confirmed',
                    result_json = ?, error = '', finished_at = ?, updated_at = ?,
                    replayed = 0, reconciled = 1
                WHERE run_id = ? AND step_id = ?
                """,
                (canonical_json(result), now, now, run_id, step_id),
            )
            checkpoint = {"last_completed_step_id": step_id}
        else:
            idempotency_results = run.idempotency_results
            checkpoint = run.checkpoint
            connection.execute(
                """
                UPDATE durable_run_steps
                SET status = 'pending', effect_state = 'none', error = '',
                    finished_at = '', updated_at = ?, reconciled = 1
                WHERE run_id = ? AND step_id = ?
                """,
                (now, run_id, step_id),
            )
        connection.execute(
            """
            UPDATE durable_runs
            SET status = 'pending', error = '', finished_at = '',
                current_step_id = ?, checkpoint_json = ?,
                idempotency_results_json = ?, updated_at = ?,
                revision = revision + 1, lease_token = '', lease_expires_at = ''
            WHERE run_id = ?
            """,
            (
                step_id,
                canonical_json(checkpoint),
                canonical_json(idempotency_results),
                now,
                run_id,
            ),
        )
        return self.require_run(connection, run_id, owner_user_id)

    def get(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        owner_user_id: str,
    ) -> DurableAgentRun | None:
        row = connection.execute(
            """
            SELECT * FROM durable_runs
            WHERE run_id = ? AND owner_user_id = ?
            """,
            (str(run_id or "").strip(), owner_user_id),
        ).fetchone()
        return self.codec.run_from_row(connection, row) if row is not None else None

    def list_runs(
        self,
        connection: sqlite3.Connection,
        *,
        owner_user_id: str,
        session_name: str | None,
        status: str | None,
        limit: int,
    ) -> list[DurableAgentRun]:
        clauses = ["owner_user_id = ?"]
        values: list[Any] = [owner_user_id]
        if session_name is not None:
            clauses.append("session_name = ?")
            values.append(session_name)
        if status is not None:
            clauses.append("status = ?")
            values.append(status)
        values.append(limit)
        rows = connection.execute(
            f"""
            SELECT * FROM durable_runs
            WHERE {' AND '.join(clauses)}
            ORDER BY updated_at DESC, created_at DESC, run_id DESC
            LIMIT ?
            """,
            values,
        ).fetchall()
        return [self.codec.run_from_row(connection, row) for row in rows]

    def prune_completed(
        self,
        connection: sqlite3.Connection,
        *,
        owner_user_id: str,
        keep: int,
    ) -> int:
        cursor = connection.execute(
            """
            DELETE FROM durable_runs
            WHERE owner_user_id = ? AND status = 'completed'
              AND run_id NOT IN (
                SELECT run_id FROM durable_runs
                WHERE owner_user_id = ? AND status = 'completed'
                ORDER BY updated_at DESC LIMIT ?
              )
            """,
            (owner_user_id, owner_user_id, keep),
        )
        return max(int(cursor.rowcount), 0)

    def require_run(
        self,
        connection: sqlite3.Connection,
        run_id: str,
        owner_user_id: str,
    ) -> DurableAgentRun:
        row = self.require_run_row(connection, run_id, owner_user_id)
        return self.codec.run_from_row(connection, row)

    @staticmethod
    def require_run_row(
        connection: sqlite3.Connection,
        run_id: str,
        owner_user_id: str,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT * FROM durable_runs
            WHERE run_id = ? AND owner_user_id = ?
            """,
            (str(run_id or "").strip(), str(owner_user_id or "").strip()),
        ).fetchone()
        if row is None:
            raise ValueError(f"Run not found: {run_id}")
        return row

    @staticmethod
    def require_claimed_row(
        connection: sqlite3.Connection,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> sqlite3.Row:
        row = DurableRunOperations.require_run_row(
            connection,
            run_id,
            owner_user_id,
        )
        if not lease_token or row["lease_token"] != lease_token:
            raise DurableRunLeaseConflict("Run lease is not owned by this executor")
        if parse_datetime(row["lease_expires_at"]) <= utc_now():
            raise DurableRunLeaseConflict("Run lease has expired")
        return row

    def make_capacity(
        self,
        connection: sqlite3.Connection,
        owner_user_id: str,
    ) -> None:
        count = int(
            connection.execute(
                "SELECT COUNT(*) FROM durable_runs WHERE owner_user_id = ?",
                (owner_user_id,),
            ).fetchone()[0]
        )
        while count >= self._max_runs:
            row = connection.execute(
                """
                SELECT run_id FROM durable_runs
                WHERE owner_user_id = ? AND status = 'completed'
                ORDER BY updated_at ASC LIMIT 1
                """,
                (owner_user_id,),
            ).fetchone()
            if row is None:
                raise ValueError(
                    "Durable run capacity is full; archive active runs first"
                )
            connection.execute(
                "DELETE FROM durable_runs WHERE run_id = ?",
                (row["run_id"],),
            )
            count -= 1


def utc_now() -> datetime:
    return datetime.now(UTC)


def now_text() -> str:
    return datetime_text(utc_now())


def datetime_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def parse_datetime(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


__all__ = ["DurableRunOperations"]
