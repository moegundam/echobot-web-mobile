from __future__ import annotations

import json
import sqlite3

from .durable_run_models import (
    DurableAgentRun,
    DurableRunStep,
    JsonValue,
    bounded_safe_mapping,
    bounded_value,
    validate_run_integrity,
)


class DurableRunCodec:
    """Converts validated SQLite rows into durable-run domain objects."""

    def run_from_row(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
    ) -> DurableAgentRun:
        step_rows = connection.execute(
            """
            SELECT * FROM durable_run_steps
            WHERE run_id = ? ORDER BY step_index
            """,
            (row["run_id"],),
        ).fetchall()
        steps = [self.step_from_row(step_row) for step_row in step_rows]
        run = DurableAgentRun(
            run_id=str(row["run_id"]),
            owner_user_id=str(row["owner_user_id"]),
            session_name=str(row["session_name"]),
            status=str(row["status"]),
            steps=steps,
            metadata=self.json_safe_mapping(
                row["metadata_json"],
                field_name="metadata",
            ),
            checkpoint=self.json_mapping(
                row["checkpoint_json"],
                field_name="checkpoint",
            ),
            idempotency_results=self.json_mapping(
                row["idempotency_results_json"],
                field_name="idempotency_results",
            ),
            current_step_id=str(row["current_step_id"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]),
            error=str(row["error"]),
            resume_count=max(int(row["resume_count"]), 0),
            revision=max(int(row["revision"]), 1),
        )
        validate_run_integrity(run)
        return run

    def step_from_row(self, row: sqlite3.Row) -> DurableRunStep:
        payload = self.json_safe_mapping(
            row["payload_json"],
            field_name=f"step {row['step_id']} payload",
        )
        result = self.json_value(
            row["result_json"],
            field_name=f"step {row['step_id']} result",
        )
        return DurableRunStep(
            step_id=str(row["step_id"]),
            kind=str(row["kind"]),
            payload=payload,
            envelope_digest=str(row["envelope_digest"]),
            idempotency_key=str(row["idempotency_key"]),
            requires_approval=bool(row["requires_approval"]),
            approval_id=str(row["approval_id"]),
            side_effect=bool(row["side_effect"]),
            status=str(row["status"]),
            effect_state=str(row["effect_state"]),
            attempts=max(int(row["attempts"]), 0),
            result=result,
            error=str(row["error"]),
            started_at=str(row["started_at"]),
            finished_at=str(row["finished_at"]),
            updated_at=str(row["updated_at"]),
            replayed=bool(row["replayed"]),
            reconciled=bool(row["reconciled"]),
        )

    @staticmethod
    def json_value(raw: str, *, field_name: str) -> JsonValue:
        try:
            value = json.loads(str(raw))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{field_name} contains invalid JSON") from exc
        return bounded_value(value, field_name=field_name)

    def json_mapping(
        self,
        raw: str,
        *,
        field_name: str,
    ) -> dict[str, JsonValue]:
        value = self.json_value(raw, field_name=field_name)
        if not isinstance(value, dict):
            raise ValueError(f"{field_name} must be an object")
        return value

    def json_safe_mapping(
        self,
        raw: str,
        *,
        field_name: str,
    ) -> dict[str, JsonValue]:
        return bounded_safe_mapping(
            self.json_mapping(raw, field_name=field_name),
            field_name=field_name,
        )


__all__ = ["DurableRunCodec"]
