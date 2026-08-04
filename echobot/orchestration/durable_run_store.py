from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from ..security import sanitize_for_persistence
from .durable_run_codec import DurableRunCodec
from .durable_run_models import (
    MAX_RUN_FIELD_BYTES,
    DurableAgentRun,
    JsonValue,
    RunStepDefinition,
    bounded_mapping,
    bounded_safe_mapping,
    bounded_value,
    build_steps,
    normalize_name,
)
from .durable_run_operations import DurableRunOperations
from .durable_run_sqlite import SqliteDurableRunDatabase
from .durable_run_step_operations import DurableRunStepOperations


MAX_DURABLE_RUNS = 1_000
MAX_LIST_LIMIT = 500
DEFAULT_LEASE_SECONDS = 30


def _sanitize_error(error: object) -> str:
    sanitized = sanitize_for_persistence(
        str(error or ""),
        max_string_bytes=MAX_RUN_FIELD_BYTES,
        preserve_secret_references=False,
    )
    return sanitized if isinstance(sanitized, str) else "[REDACTED]"


def _sanitize_durable_value(value: JsonValue) -> JsonValue:
    return sanitize_for_persistence(
        value,
        max_depth=10,
        max_items=256,
        max_string_bytes=MAX_RUN_FIELD_BYTES,
        preserve_secret_references=False,
    )


class DurableRunStore:
    """Async facade for owner-scoped, transactional durable agent runs."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_runs: int = MAX_DURABLE_RUNS,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> None:
        self._max_runs = max(int(max_runs), 1)
        self._lease_seconds = max(int(lease_seconds), 5)
        self._database = SqliteDurableRunDatabase(path)
        codec = DurableRunCodec()
        self._operations = DurableRunOperations(
            max_runs=self._max_runs,
            lease_seconds=self._lease_seconds,
            codec=codec,
        )
        self._step_operations = DurableRunStepOperations(self._operations)

    @property
    def lease_seconds(self) -> int:
        return self._lease_seconds

    async def create(
        self,
        *,
        owner_user_id: str,
        session_name: str,
        steps: list[RunStepDefinition],
        metadata: dict[str, JsonValue] | None = None,
        run_id: str | None = None,
    ) -> DurableAgentRun:
        owner = normalize_name(owner_user_id, field_name="owner_user_id")
        session = normalize_name(session_name, field_name="session_name")
        normalized_steps = build_steps(list(steps))
        normalized_metadata = bounded_safe_mapping(
            metadata or {},
            field_name="metadata",
        )
        normalized_run_id = normalize_name(
            str(run_id or "").strip() or uuid.uuid4().hex,
            field_name="run_id",
        )
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.create(
                connection,
                run_id=normalized_run_id,
                owner_user_id=owner,
                session_name=session,
                steps=normalized_steps,
                metadata=normalized_metadata,
            ),
        )

    async def get(
        self,
        run_id: str,
        *,
        owner_user_id: str,
    ) -> DurableAgentRun | None:
        owner = normalize_name(owner_user_id, field_name="owner_user_id")
        return await asyncio.to_thread(
            self._database.read,
            lambda connection: self._operations.get(connection, run_id, owner),
        )

    async def list_runs(
        self,
        *,
        owner_user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[DurableAgentRun]:
        owner = normalize_name(owner_user_id, field_name="owner_user_id")
        normalized_limit = min(max(int(limit), 1), MAX_LIST_LIMIT)
        return await asyncio.to_thread(
            self._database.read,
            lambda connection: self._operations.list_runs(
                connection,
                owner_user_id=owner,
                session_name=session_name,
                status=status,
                limit=normalized_limit,
            ),
        )

    async def claim_execution(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        owner = normalize_name(owner_user_id, field_name="owner_user_id")
        token = normalize_name(lease_token, field_name="lease_token")
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.claim(
                connection,
                run_id=run_id,
                owner_user_id=owner,
                lease_token=token,
            ),
        )

    async def renew_execution(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> None:
        await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.renew(
                connection,
                run_id=run_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            ),
        )

    async def mark_step_running(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._step_operations.mark_running(
                connection,
                run_id=run_id,
                step_id=step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            ),
        )

    async def checkpoint(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
        step_id: str,
        checkpoint: dict[str, JsonValue],
    ) -> DurableAgentRun:
        sanitized_checkpoint = _sanitize_durable_value(checkpoint)
        if not isinstance(sanitized_checkpoint, dict):
            raise ValueError("checkpoint must be an object")
        normalized = bounded_mapping(sanitized_checkpoint, field_name="checkpoint")
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._step_operations.checkpoint(
                connection,
                run_id=run_id,
                step_id=step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
                checkpoint=normalized,
            ),
        )

    async def mark_step_completed(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
        result: JsonValue,
        replayed: bool = False,
        reconciled: bool = False,
    ) -> DurableAgentRun:
        sanitized_result = _sanitize_durable_value(result)
        normalized_result = bounded_value(sanitized_result, field_name="step result")
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._step_operations.mark_completed(
                connection,
                run_id=run_id,
                step_id=step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
                result=normalized_result,
                replayed=replayed,
                reconciled=reconciled,
            ),
        )

    async def mark_step_failed(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
        error: str,
    ) -> DurableAgentRun:
        return await self._finish_step(
            run_id,
            step_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            step_status="failed",
            run_status="failed",
            effect_state="none",
            error=_sanitize_error(error),
        )

    async def mark_step_unconfirmed(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
        error: str,
    ) -> DurableAgentRun:
        return await self._finish_step(
            run_id,
            step_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            step_status="unconfirmed",
            run_status="unconfirmed",
            effect_state="unconfirmed",
            error=_sanitize_error(error),
        )

    async def mark_waiting_for_approval(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        return await self._finish_step(
            run_id,
            step_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
            step_status="waiting_for_approval",
            run_status="waiting_for_approval",
            effect_state="none",
            error="",
            mark_finished=False,
        )

    async def mark_completed(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.mark_completed(
                connection,
                run_id=run_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            ),
        )

    async def interrupt_execution(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.interrupt(
                connection,
                run_id,
                owner_user_id,
                lease_token,
            ),
        )

    async def reconcile_step(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        resolution: str,
        result: JsonValue = None,
    ) -> DurableAgentRun:
        normalized_resolution = str(resolution or "").strip().lower()
        if normalized_resolution not in {"completed", "retry"}:
            raise ValueError("resolution must be 'completed' or 'retry'")
        normalized_result = (
            bounded_value(
                _sanitize_durable_value(result),
                field_name="reconciled result",
            )
            if normalized_resolution == "completed"
            else None
        )
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.reconcile(
                connection,
                run_id=run_id,
                step_id=step_id,
                owner_user_id=owner_user_id,
                resolution=normalized_resolution,
                result=normalized_result,
            ),
        )

    async def prune_completed(
        self,
        *,
        owner_user_id: str,
        keep: int = 100,
    ) -> int:
        owner = normalize_name(owner_user_id, field_name="owner_user_id")
        normalized_keep = max(int(keep), 0)
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._operations.prune_completed(
                connection,
                owner_user_id=owner,
                keep=normalized_keep,
            ),
        )

    async def close(self) -> None:
        await asyncio.to_thread(self._database.close)

    async def _finish_step(
        self,
        run_id: str,
        step_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
        step_status: str,
        run_status: str,
        effect_state: str,
        error: str,
        mark_finished: bool = True,
    ) -> DurableAgentRun:
        normalized_error = str(error)[:4000]
        return await asyncio.to_thread(
            self._database.write,
            lambda connection: self._step_operations.finish(
                connection,
                run_id=run_id,
                step_id=step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
                step_status=step_status,
                run_status=run_status,
                effect_state=effect_state,
                error=normalized_error,
                mark_finished=mark_finished,
            ),
        )


__all__ = ["DurableRunStore"]
