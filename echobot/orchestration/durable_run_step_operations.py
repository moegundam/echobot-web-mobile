from __future__ import annotations

import sqlite3
from collections.abc import Callable

from .durable_run_models import (
    DurableAgentRun,
    JsonValue,
    bounded_mapping,
    canonical_json,
)
from .durable_run_operations import DurableRunOperations, now_text


Mutation = Callable[[sqlite3.Connection, str], object]


class DurableRunStepOperations:
    """Synchronous SQL operations for durable-run step state changes."""

    def __init__(self, runs: DurableRunOperations) -> None:
        self._runs = runs

    def mark_running(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        step_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        def mutation(target: sqlite3.Connection, now: str) -> object:
            cursor = target.execute(
                """
                UPDATE durable_run_steps
                SET status = 'running',
                    effect_state = CASE side_effect
                        WHEN 1 THEN 'in_flight' ELSE 'none' END,
                    attempts = attempts + 1,
                    error = '', started_at = ?, finished_at = '',
                    updated_at = ?, replayed = 0, reconciled = 0
                WHERE run_id = ? AND step_id = ?
                  AND status IN ('pending', 'failed', 'interrupted',
                                 'waiting_for_approval')
                """,
                (now, now, run_id, step_id),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    f"Run step cannot transition to running: {step_id}"
                )
            return cursor

        return self.mutate_claimed(
            connection,
            run_id=run_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            mutation=mutation,
            current_step_id=step_id,
        )

    def checkpoint(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        step_id: str,
        owner_user_id: str,
        lease_token: str,
        checkpoint: dict[str, JsonValue],
    ) -> DurableAgentRun:
        row = connection.execute(
            """
            SELECT status FROM durable_run_steps
            WHERE run_id = ? AND step_id = ?
            """,
            (run_id, step_id),
        ).fetchone()
        if row is None:
            raise ValueError(f"Run step not found: {step_id}")
        if row["status"] != "running":
            raise ValueError("Only a running step may write a checkpoint")
        return self.mutate_claimed(
            connection,
            run_id=run_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            mutation=lambda _connection, _now: None,
            current_step_id=step_id,
            checkpoint=checkpoint,
        )

    def mark_completed(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        step_id: str,
        owner_user_id: str,
        lease_token: str,
        result: JsonValue,
        replayed: bool,
        reconciled: bool,
    ) -> DurableAgentRun:
        def mutation(target: sqlite3.Connection, now: str) -> None:
            row = target.execute(
                """
                SELECT idempotency_key, side_effect
                FROM durable_run_steps
                WHERE run_id = ? AND step_id = ?
                """,
                (run_id, step_id),
            ).fetchone()
            if row is None:
                raise ValueError(f"Run step not found: {step_id}")
            run_row = self._runs.require_claimed_row(
                target,
                run_id,
                owner_user_id,
                lease_token,
            )
            idempotency_results = self._runs.codec.json_mapping(
                run_row["idempotency_results_json"],
                field_name="idempotency_results",
            )
            if row["idempotency_key"]:
                idempotency_results[str(row["idempotency_key"])] = result
                idempotency_results = bounded_mapping(
                    idempotency_results,
                    field_name="idempotency_results",
                )
            target.execute(
                """
                UPDATE durable_run_steps
                SET status = 'completed',
                    effect_state = CASE side_effect
                        WHEN 1 THEN 'confirmed' ELSE 'none' END,
                    result_json = ?, error = '', finished_at = ?, updated_at = ?,
                    replayed = ?, reconciled = ?
                WHERE run_id = ? AND step_id = ?
                """,
                (
                    canonical_json(result),
                    now,
                    now,
                    int(replayed),
                    int(reconciled),
                    run_id,
                    step_id,
                ),
            )
            target.execute(
                """
                UPDATE durable_runs
                SET checkpoint_json = ?, idempotency_results_json = ?
                WHERE run_id = ?
                """,
                (
                    canonical_json({"last_completed_step_id": step_id}),
                    canonical_json(idempotency_results),
                    run_id,
                ),
            )

        return self.mutate_claimed(
            connection,
            run_id=run_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            mutation=mutation,
            current_step_id=step_id,
        )

    def finish(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        step_id: str,
        owner_user_id: str,
        lease_token: str,
        step_status: str,
        run_status: str,
        effect_state: str,
        error: str,
        mark_finished: bool,
    ) -> DurableAgentRun:
        self._runs.require_claimed_row(
            connection,
            run_id,
            owner_user_id,
            lease_token,
        )
        now = now_text()
        cursor = connection.execute(
            """
            UPDATE durable_run_steps
            SET status = ?, effect_state = ?, error = ?,
                finished_at = ?, updated_at = ?
            WHERE run_id = ? AND step_id = ?
            """,
            (
                step_status,
                effect_state,
                error,
                now if mark_finished else "",
                now,
                run_id,
                step_id,
            ),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"Run step not found: {step_id}")
        connection.execute(
            """
            UPDATE durable_runs
            SET status = ?, error = ?, current_step_id = ?,
                finished_at = ?, updated_at = ?, revision = revision + 1,
                lease_token = '', lease_expires_at = ''
            WHERE run_id = ?
            """,
            (
                run_status,
                error,
                step_id,
                now if mark_finished else "",
                now,
                run_id,
            ),
        )
        return self._runs.require_run(connection, run_id, owner_user_id)

    def mutate_claimed(
        self,
        connection: sqlite3.Connection,
        *,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
        mutation: Mutation,
        current_step_id: str,
        checkpoint: dict[str, JsonValue] | None = None,
    ) -> DurableAgentRun:
        self._runs.require_claimed_row(
            connection,
            run_id,
            owner_user_id,
            lease_token,
        )
        now = now_text()
        mutation(connection, now)
        fields = [
            "status = 'running'",
            "current_step_id = ?",
            "updated_at = ?",
            "revision = revision + 1",
        ]
        values: list[object] = [current_step_id, now]
        if checkpoint is not None:
            fields.append("checkpoint_json = ?")
            values.append(canonical_json(checkpoint))
        values.append(run_id)
        connection.execute(
            f"UPDATE durable_runs SET {', '.join(fields)} WHERE run_id = ?",
            values,
        )
        return self._runs.require_run(connection, run_id, owner_user_id)


__all__ = ["DurableRunStepOperations"]
