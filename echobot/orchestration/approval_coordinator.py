"""Approval workflow methods shared by ConversationCoordinator.

The mixin deliberately keeps self-owned dependencies and lock methods unchanged,
so existing coordinator patch points and async serialization remain intact.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..models import message_content_to_text
from ..runtime.session_runner import continuation_response_sha256
from ..session_policy import SessionExecutionPolicy
from ..tools import ApprovalRequest, ApprovalValidationError
from .approval_resume import (
    ApprovalResumeService,
    ContinuationRetryAuthorization,
    ToolResultReconciliationAuthorization,
)
from .conversation_state import (
    approval_visible_finalization_status as _approval_visible_finalization_status,
    message_content_sha256 as _message_content_sha256,
)
from .jobs import ConversationJob
from .response_language import response_language_instruction
from .turn_runtime import apply_session_policy


APPROVAL_EXPIRED_TEXT = "Tool approval expired before execution."
APPROVAL_WAITING_TEXT = "Tool execution is waiting for operator approval."


class ApprovalCoordinatorMixin:
    async def list_tool_approvals(
        self,
        *,
        owner_user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        service = self._require_approval_resume_service()
        approvals = await service.list_requests(
            owner_user_id=owner_user_id,
            session_name=session_name,
            status=status,
            limit=limit,
        )
        for approval in approvals:
            if approval.status == "expired":
                await self._cancel_expired_approval_job(approval)
            else:
                await self._reconcile_orphaned_approval_job(approval)
        return approvals

    async def approve_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        if approval.status not in {"pending", "approved", "consumed"}:
            raise ApprovalValidationError(
                f"Approval is {approval.status}, not actionable."
            )
        if approval.status == "consumed":
            job = await self._jobs.get(approval.run_id)
            if job is not None and await self._is_idempotently_resumed_job(
                job,
                approval,
            ):
                return approval
            await self._require_approval_job(approval)
            return approval
        try:
            await self._require_approval_job(approval)
        except ApprovalValidationError:
            current = await service.get_owned(
                approval_id,
                owner_user_id=owner_user_id,
            )
            if current.status != approval.status:
                raise ApprovalValidationError(
                    f"Approval is {current.status}, not actionable."
                )
            raise
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        if approval.status == "approved":
            return approval
        try:
            return await service.approve(
                approval_id,
                owner_user_id=owner_user_id,
                actor_role=actor_role,
            )
        except ApprovalValidationError:
            current = await service.get_owned(
                approval_id,
                owner_user_id=owner_user_id,
            )
            await self._raise_if_approval_expired(current)
            raise

    async def reject_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        existing_job = await self._jobs.get(approval.run_id)
        if (
            approval.status == "rejected"
            and existing_job is not None
            and existing_job.session_name == approval.session_name
            and existing_job.status == "cancelled"
        ):
            rejection_text = "Tool execution was rejected by the operator."
            await self._append_visible_assistant_message(
                existing_job.session_name,
                rejection_text,
                idempotency_key=f"approval:{approval.approval_id}:rejected",
                source_result_sha256=_message_content_sha256(rejection_text),
            )
            return existing_job
        job = await self._require_approval_job(approval)
        lock = await self._session_lock(job.session_name)
        async with lock:
            if approval.status != "rejected":
                try:
                    await service.reject(
                        approval_id,
                        owner_user_id=owner_user_id,
                        actor_role=actor_role,
                    )
                except ApprovalValidationError:
                    current = await service.get_owned(
                        approval_id,
                        owner_user_id=owner_user_id,
                    )
                    await self._raise_if_approval_expired(current)
                    raise
            rejection_text = "Tool execution was rejected by the operator."
            await self._append_visible_assistant_message(
                job.session_name,
                rejection_text,
                idempotency_key=(
                    f"approval:{approval.approval_id}:rejected"
                ),
                source_result_sha256=_message_content_sha256(rejection_text),
            )
            updated = await self._jobs.set_cancelled(
                job.job_id,
                final_response=rejection_text,
                final_response_content=rejection_text,
                steps=job.steps,
            )
            if updated is None:
                raise ValueError(f"Job not found: {job.job_id}")
            return updated

    async def resume_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None:
            raise ValueError(f"Job not found: {approval.run_id}")
        if await self._is_idempotently_resumed_job(job, approval):
            return job
        await self._require_approval_job(approval)

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._require_approval_job(approval)
            role_card = self._role_registry.require(current_job.role_name)
            turn_runtime = await self._resolve_turn_runtime(
                current_job.session_name,
                role_card.name,
            )
            turn_runtime = apply_session_policy(
                turn_runtime,
                SessionExecutionPolicy.from_snapshot(
                    current_job.policy_snapshot,
                    fail_closed=True,
                ),
            )
            roleplay_engine = self._roleplay_engine.for_turn(
                provider=turn_runtime.roleplay_provider,
                temperature=turn_runtime.temperature,
                max_tokens=turn_runtime.max_tokens,
            )
            try:
                outcome = await service.resume(
                    approval_id,
                    owner_user_id=owner_user_id,
                    actor_role=actor_role,
                    session_name=current_job.session_name,
                    job_id=current_job.job_id,
                    route_mode=current_job.route_mode or "force_agent",
                    response_language_message=response_language_instruction(
                        current_job.response_language
                    ),
                    trace_run_id=current_job.trace_run_id,
                    temperature=turn_runtime.temperature,
                    max_tokens=turn_runtime.max_tokens,
                    provider=turn_runtime.agent_provider,
                    privacy_mode=turn_runtime.policy.privacy_mode,
                )
                if outcome.execution is None:
                    return await self._persist_resumed_wait(
                        current_job,
                        status=outcome.status,
                        pending_user_input=outcome.pending_user_input,
                    )

                execution = outcome.execution
                raw_content = message_content_to_text(
                    execution.agent_result.response.message.content
                ).strip()
                awaiting_user_input = (
                    execution.agent_result.status == "waiting_for_input"
                )
                awaiting_approval = (
                    execution.agent_result.status == "waiting_for_approval"
                )
                final_text, final_content, _visible_role_name = (
                    await self._finalize_visible_result(
                        current_job.session_name,
                        prompt=current_job.prompt,
                        image_urls=current_job.image_urls,
                        file_attachments=current_job.file_attachments,
                        raw_content=raw_content,
                        is_error=False,
                        outbound_content_blocks=list(
                            execution.agent_result.outbound_content_blocks or []
                        ),
                        bypass_roleplay=awaiting_user_input or awaiting_approval,
                        direct_response_content=(
                            execution.agent_result.response.message.content
                            if awaiting_user_input or awaiting_approval
                            else ""
                        ),
                        pending_user_input=(
                            execution.agent_result.pending_user_input
                            if awaiting_user_input
                            else None
                        ),
                        pending_user_input_job_id=(
                            current_job.job_id if awaiting_user_input else None
                        ),
                        response_language=current_job.response_language,
                        roleplay_engine=roleplay_engine,
                        idempotency_key=(
                            f"approval:{approval.approval_id}:visible:"
                            f"{execution.agent_result.status}"
                        ),
                        source_result_sha256=continuation_response_sha256(
                            execution.agent_result.response.message
                        ),
                    )
                )
                if awaiting_user_input:
                    updated = await self._jobs.set_waiting_for_input(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                        pending_user_input=execution.agent_result.pending_user_input,
                    )
                elif awaiting_approval:
                    updated = await self._jobs.set_waiting_for_approval(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                        pending_approval=execution.agent_result.pending_user_input,
                    )
                else:
                    updated = await self._jobs.set_completed(
                        current_job.job_id,
                        final_response=final_text,
                        final_response_content=final_content,
                        steps=execution.agent_result.steps,
                    )
                if updated is None:
                    raise ValueError(f"Job not found: {current_job.job_id}")
                return updated
            except Exception as exc:
                await self._jobs.set_approval_resume_failed(
                    current_job.job_id,
                    error=str(exc),
                )
                raise

    async def reconcile_unreceipted_continuation_retry(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_unreceipted_continuation: bool,
    ) -> tuple[ContinuationRetryAuthorization, ConversationJob]:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._jobs.get(approval.run_id)
            if current_job is None or current_job.session_name != approval.session_name:
                raise ValueError(f"Job not found: {approval.run_id}")
            pending = current_job.pending_approval or {}
            if (
                current_job.status not in {"failed", "waiting_for_approval"}
                or str(pending.get("approval_id", "")) != approval.approval_id
            ):
                raise ApprovalValidationError(
                    "Approval is not the recoverable pending action for this job."
                )
            authorization = (
                await service.authorize_unreceipted_continuation_retry(
                    approval.approval_id,
                    owner_user_id=owner_user_id,
                    actor_role=actor_role,
                    session_name=current_job.session_name,
                    job_id=current_job.job_id,
                    acknowledge_unreceipted_continuation=(
                        acknowledge_unreceipted_continuation
                    ),
                )
            )
            restored = await self._jobs.set_waiting_for_approval(
                current_job.job_id,
                final_response=current_job.final_response,
                final_response_content=current_job.final_response_content,
                steps=current_job.steps,
                pending_approval={
                    "approval_id": approval.approval_id,
                    "tool_name": approval.tool_name,
                },
            )
            if restored is None:
                raise ValueError(f"Job not found: {current_job.job_id}")
            return authorization, restored

    async def reconcile_unreceipted_tool_result(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_tool_result_is_verified: bool,
        result_content: str,
    ) -> tuple[ToolResultReconciliationAuthorization, ConversationJob]:
        service = self._require_approval_resume_service()
        approval = await service.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        await self._raise_if_approval_expired(approval)
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")

        lock = await self._session_lock(job.session_name)
        async with lock:
            current_job = await self._jobs.get(approval.run_id)
            if (
                current_job is None
                or current_job.session_name != approval.session_name
            ):
                raise ValueError(f"Job not found: {approval.run_id}")
            pending = current_job.pending_approval or {}
            if (
                current_job.status not in {"failed", "waiting_for_approval"}
                or str(pending.get("approval_id", "")) != approval.approval_id
            ):
                raise ApprovalValidationError(
                    "Approval is not the recoverable pending action for this job."
                )
            authorization = await service.reconcile_unreceipted_tool_result(
                approval.approval_id,
                owner_user_id=owner_user_id,
                actor_role=actor_role,
                session_name=current_job.session_name,
                job_id=current_job.job_id,
                acknowledge_tool_result_is_verified=(
                    acknowledge_tool_result_is_verified
                ),
                result_content=result_content,
                trace_run_id=current_job.trace_run_id,
            )
            restored = await self._jobs.set_waiting_for_approval(
                current_job.job_id,
                final_response=current_job.final_response,
                final_response_content=current_job.final_response_content,
                steps=current_job.steps,
                pending_approval={
                    "approval_id": approval.approval_id,
                    "tool_name": approval.tool_name,
                },
            )
            if restored is None:
                raise ValueError(f"Job not found: {current_job.job_id}")
            return authorization, restored

    def _require_approval_resume_service(self) -> ApprovalResumeService:
        if self._approval_resume_service is None:
            raise RuntimeError("Tool approval resume service is unavailable")
        return self._approval_resume_service

    async def _require_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob:
        job = await self._reconcile_orphaned_approval_job(approval)
        if job is None or job.session_name != approval.session_name:
            raise ValueError(f"Job not found: {approval.run_id}")
        pending = job.pending_approval or {}
        if (
            job.status != "waiting_for_approval"
            or str(pending.get("approval_id", "")) != approval.approval_id
        ):
            raise ApprovalValidationError(
                "Approval is not the pending action for this job."
            )
        return job

    async def _refresh_job_approval_state(
        self,
        job: ConversationJob,
    ) -> ConversationJob:
        if self._approval_resume_service is None:
            return job
        approvals = await self._approval_resume_service.list_requests(
            owner_user_id=job.actor_user_id,
            session_name=job.session_name,
            limit=100,
        )
        refreshed = job
        for approval in approvals:
            if approval.run_id != job.job_id:
                continue
            if approval.status == "expired":
                cancelled = await self._cancel_expired_approval_job(approval)
                if cancelled is not None:
                    refreshed = cancelled
                continue
            reconciled = await self._reconcile_orphaned_approval_job(approval)
            if reconciled is not None:
                refreshed = reconciled
        return refreshed

    async def _reconcile_orphaned_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob | None:
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            return job
        pending = job.pending_approval or {}
        if (
            job.status == "waiting_for_approval"
            and str(pending.get("approval_id", "")) == approval.approval_id
        ):
            return job
        if approval.status not in {"pending", "approved"}:
            return job
        if job.status not in {"running", "failed"}:
            return job
        service = self._require_approval_resume_service()
        if not await service.has_persisted_pending_action(approval):
            if job.status == "failed":
                invalidated = await service.invalidate_orphaned(approval)
                approval.status = invalidated.status
                approval.updated_at = invalidated.updated_at
                approval.approved_by = invalidated.approved_by
            return job
        try:
            steps = max(int(approval.step_id), 1)
        except (TypeError, ValueError):
            steps = max(job.steps, 1)
        return await self._jobs.set_waiting_for_approval(
            job.job_id,
            final_response=APPROVAL_WAITING_TEXT,
            final_response_content=APPROVAL_WAITING_TEXT,
            steps=max(job.steps, steps),
            pending_approval={
                "approval_id": approval.approval_id,
                "tool_name": approval.tool_name,
            },
        )

    async def _is_idempotently_resumed_job(
        self,
        job: ConversationJob,
        approval: ApprovalRequest,
    ) -> bool:
        if approval.status != "consumed":
            return False
        if job.session_name != approval.session_name:
            return False
        pending = job.pending_approval or {}
        pending_approval_id = str(pending.get("approval_id", "")).strip()
        if (
            job.status == "waiting_for_approval"
            and pending_approval_id
            and pending_approval_id != approval.approval_id
        ):
            return True
        if job.status not in {"completed", "waiting_for_input"}:
            return False
        lock = await self._session_lock(job.session_name)
        async with lock:
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                job.session_name,
            )
            finalized_status = _approval_visible_finalization_status(
                session,
                approval.approval_id,
            )
        return finalized_status == job.status

    async def _raise_if_approval_expired(
        self,
        approval: ApprovalRequest,
    ) -> None:
        if approval.status != "expired":
            return
        await self._cancel_expired_approval_job(approval)
        raise ApprovalValidationError("Approval has expired.")

    async def _cancel_expired_approval_job(
        self,
        approval: ApprovalRequest,
    ) -> ConversationJob | None:
        job = await self._jobs.get(approval.run_id)
        if job is None or job.session_name != approval.session_name:
            return None
        pending = job.pending_approval or {}
        if (
            job.status != "waiting_for_approval"
            or str(pending.get("approval_id", "")) != approval.approval_id
        ):
            return job
        return await self._jobs.set_cancelled(
            job.job_id,
            final_response=APPROVAL_EXPIRED_TEXT,
            final_response_content=APPROVAL_EXPIRED_TEXT,
            steps=job.steps,
        )

    async def _reconcile_session_approval_jobs(
        self,
        *,
        owner_user_id: str,
        session_name: str,
    ) -> None:
        if self._approval_resume_service is None:
            return
        approvals = await self._approval_resume_service.list_requests(
            owner_user_id=owner_user_id,
            session_name=session_name,
            limit=100,
        )
        for approval in approvals:
            if approval.status == "expired":
                await self._cancel_expired_approval_job(approval)
            else:
                await self._reconcile_orphaned_approval_job(approval)

    async def _persist_resumed_wait(
        self,
        job: ConversationJob,
        *,
        status: str,
        pending_user_input: dict[str, Any] | None,
    ) -> ConversationJob:
        if status == "waiting_for_input":
            updated = await self._jobs.set_waiting_for_input(
                job.job_id,
                final_response=job.final_response,
                final_response_content=job.final_response_content,
                steps=job.steps,
                pending_user_input=pending_user_input,
            )
        elif status == "waiting_for_approval":
            updated = await self._jobs.set_waiting_for_approval(
                job.job_id,
                final_response=job.final_response,
                final_response_content=job.final_response_content,
                steps=job.steps,
                pending_approval=pending_user_input,
            )
        else:
            raise RuntimeError(f"Unsupported resumed wait status: {status}")
        if updated is None:
            raise ValueError(f"Job not found: {job.job_id}")
        return updated
