from __future__ import annotations

import asyncio
import uuid
import weakref
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from contextlib import suppress
from typing import Any

from .durable_run_models import (
    DurableAgentRun,
    DurableRunLeaseConflict,
    DurableRunReconciliationRequired,
    DurableRunStep,
    JsonValue,
    RUN_RESUMABLE_STATUSES,
    RunStepDefinition,
    require_step,
    validate_run_integrity,
)
from .durable_run_store import DurableRunStore


StepExecutor = Callable[
    [DurableAgentRun, DurableRunStep],
    Awaitable[JsonValue],
]
ApprovalChecker = Callable[
    [DurableAgentRun, DurableRunStep],
    Awaitable[bool],
]


class DurableRunEngine:
    def __init__(
        self,
        store: DurableRunStore,
        *,
        execute_step: StepExecutor,
        approval_checker: ApprovalChecker | None = None,
        claim_wait_seconds: float = 10.0,
        heartbeat_seconds: float = 5.0,
    ) -> None:
        self.store = store
        self._execute_step = execute_step
        self._approval_checker = approval_checker
        self._claim_wait_seconds = max(float(claim_wait_seconds), 0.1)
        requested_heartbeat = max(float(heartbeat_seconds), 0.1)
        self._heartbeat_seconds = min(
            requested_heartbeat,
            max(float(store.lease_seconds) / 3.0, 0.1),
        )
        self._locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._locks_guard = asyncio.Lock()

    async def create_run(
        self,
        *,
        owner_user_id: str,
        session_name: str,
        steps: Sequence[RunStepDefinition],
        metadata: dict[str, JsonValue] | None = None,
        run_id: str | None = None,
    ) -> DurableAgentRun:
        return await self.store.create(
            owner_user_id=owner_user_id,
            session_name=session_name,
            steps=list(steps),
            metadata=metadata,
            run_id=run_id,
        )

    async def execute(
        self,
        run_id: str,
        *,
        owner_user_id: str,
    ) -> DurableAgentRun:
        lock = await self._run_lock(run_id)
        async with lock:
            existing = await self._require_owned_run(run_id, owner_user_id)
            validate_run_integrity(existing)
            if existing.status == "completed":
                return existing
            self._reject_unconfirmed(existing)

            lease_token = uuid.uuid4().hex
            claimed = await self._claim_or_wait(
                run_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            )
            if claimed.status == "completed":
                return claimed
            self._reject_unconfirmed(claimed)

            try:
                return await self._with_lease_heartbeat(
                    self._execute_claimed(
                        claimed,
                        owner_user_id=owner_user_id,
                        lease_token=lease_token,
                    ),
                    run_id=run_id,
                    owner_user_id=owner_user_id,
                    lease_token=lease_token,
                )
            except BaseException:
                with suppress(Exception):
                    await self.store.interrupt_execution(
                        run_id,
                        owner_user_id=owner_user_id,
                        lease_token=lease_token,
                    )
                raise

    async def resume(
        self,
        run_id: str,
        *,
        owner_user_id: str,
    ) -> DurableAgentRun:
        run = await self._require_owned_run(run_id, owner_user_id)
        validate_run_integrity(run)
        self._reject_unconfirmed(run)
        if run.status not in RUN_RESUMABLE_STATUSES:
            if run.status == "completed":
                return run
            raise ValueError(f"Run cannot be resumed from status: {run.status}")
        return await self.execute(run_id, owner_user_id=owner_user_id)

    async def reconcile_step_result(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        step_id: str,
        result: JsonValue,
    ) -> DurableAgentRun:
        lock = await self._run_lock(run_id)
        async with lock:
            run = await self._require_owned_run(run_id, owner_user_id)
            validate_run_integrity(run)
            return await self.store.reconcile_step(
                run_id,
                step_id,
                owner_user_id=owner_user_id,
                resolution="completed",
                result=result,
            )

    async def reconcile_step_retry(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        step_id: str,
    ) -> DurableAgentRun:
        lock = await self._run_lock(run_id)
        async with lock:
            run = await self._require_owned_run(run_id, owner_user_id)
            validate_run_integrity(run)
            return await self.store.reconcile_step(
                run_id,
                step_id,
                owner_user_id=owner_user_id,
                resolution="retry",
            )

    async def _execute_claimed(
        self,
        run: DurableAgentRun,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        for step in run.steps:
            if step.status == "completed":
                continue
            if step.status == "unconfirmed":
                raise self._reconciliation_error(run, step)
            if step.requires_approval:
                try:
                    approved = await self._is_approved(run, step)
                except Exception as exc:
                    return await self.store.mark_step_failed(
                        run.run_id,
                        step.step_id,
                        owner_user_id=owner_user_id,
                        lease_token=lease_token,
                        error=f"Approval readiness check failed: {exc}",
                    )
                if not approved:
                    return await self.store.mark_waiting_for_approval(
                        run.run_id,
                        step.step_id,
                        owner_user_id=owner_user_id,
                        lease_token=lease_token,
                    )
            if step.idempotency_key in run.idempotency_results:
                run = await self.store.mark_step_completed(
                    run.run_id,
                    step.step_id,
                    owner_user_id=owner_user_id,
                    lease_token=lease_token,
                    result=run.idempotency_results[step.idempotency_key],
                    replayed=True,
                )
                continue

            run = await self.store.mark_step_running(
                run.run_id,
                step.step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            )
            active_step = require_step(run, step.step_id)
            try:
                result = await self._execute_step(run, active_step)
            except Exception as exc:
                if active_step.side_effect:
                    return await self.store.mark_step_unconfirmed(
                        run.run_id,
                        step.step_id,
                        owner_user_id=owner_user_id,
                        lease_token=lease_token,
                        error=(
                            "Side-effect executor failed after dispatch; "
                            f"outcome requires reconciliation: {exc}"
                        ),
                    )
                return await self.store.mark_step_failed(
                    run.run_id,
                    step.step_id,
                    owner_user_id=owner_user_id,
                    lease_token=lease_token,
                    error=str(exc),
                )
            run = await self.store.mark_step_completed(
                run.run_id,
                step.step_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
                result=result,
            )

        return await self.store.mark_completed(
            run.run_id,
            owner_user_id=owner_user_id,
            lease_token=lease_token,
        )

    async def _claim_or_wait(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._claim_wait_seconds
        while True:
            try:
                return await self.store.claim_execution(
                    run_id,
                    owner_user_id=owner_user_id,
                    lease_token=lease_token,
                )
            except DurableRunLeaseConflict:
                run = await self._require_owned_run(run_id, owner_user_id)
                if run.status == "completed":
                    return run
                self._reject_unconfirmed(run)
                if loop.time() >= deadline:
                    raise
                await asyncio.sleep(0.02)

    async def _with_lease_heartbeat(
        self,
        execution: Coroutine[Any, Any, DurableAgentRun],
        *,
        run_id: str,
        owner_user_id: str,
        lease_token: str,
    ) -> DurableAgentRun:
        work = asyncio.create_task(execution)
        heartbeat = asyncio.create_task(
            self._heartbeat_loop(
                run_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            )
        )
        try:
            done, _pending = await asyncio.wait(
                {work, heartbeat},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if work in done:
                return await work
            if heartbeat in done:
                failure = heartbeat.exception()
                if failure is None:
                    failure = RuntimeError("Run lease heartbeat stopped unexpectedly")
                work.cancel()
                with suppress(asyncio.CancelledError):
                    await work
                raise failure
            return await work
        finally:
            if not work.done():
                work.cancel()
                with suppress(asyncio.CancelledError):
                    await work
            if not heartbeat.done():
                heartbeat.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await heartbeat

    async def _heartbeat_loop(
        self,
        run_id: str,
        *,
        owner_user_id: str,
        lease_token: str,
    ) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            await self.store.renew_execution(
                run_id,
                owner_user_id=owner_user_id,
                lease_token=lease_token,
            )

    @staticmethod
    def _reject_unconfirmed(run: DurableAgentRun) -> None:
        for step in run.steps:
            if step.status == "unconfirmed":
                raise DurableRunEngine._reconciliation_error(run, step)

    @staticmethod
    def _reconciliation_error(
        run: DurableAgentRun,
        step: DurableRunStep,
    ) -> DurableRunReconciliationRequired:
        return DurableRunReconciliationRequired(
            f"Run {run.run_id} step {step.step_id} is unconfirmed; "
            "reconcile its result or explicitly allow a retry"
        )

    async def _is_approved(
        self,
        run: DurableAgentRun,
        step: DurableRunStep,
    ) -> bool:
        """Check readiness; the tool executor consumes the one-shot approval."""
        if self._approval_checker is None:
            return False
        return bool(await self._approval_checker(run, step))

    async def _require_owned_run(
        self,
        run_id: str,
        owner_user_id: str,
    ) -> DurableAgentRun:
        run = await self.store.get(run_id, owner_user_id=owner_user_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        return run

    async def _run_lock(self, run_id: str) -> asyncio.Lock:
        async with self._locks_guard:
            lock = self._locks.get(run_id)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[run_id] = lock
            return lock


__all__ = ["ApprovalChecker", "DurableRunEngine", "StepExecutor"]
