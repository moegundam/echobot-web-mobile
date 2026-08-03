from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..runtime.session_runner import (
    ApprovedToolDispatch,
    SessionAgentRunner,
    SessionRunResult,
    continuation_response_sha256,
)
from ..tools import (
    ApprovalRequest,
    ApprovalRequestStore,
    ApprovalValidationError,
    ToolExecutionContext,
)
from .durable_runs import (
    DurableAgentRun,
    DurableRunEngine,
    DurableRunLeaseConflict,
    DurableRunReconciliationRequired,
    DurableRunStore,
    RunStepDefinition,
)


@dataclass(slots=True)
class ApprovalResumeOutcome:
    approval: ApprovalRequest
    durable_run: DurableAgentRun
    status: str
    execution: SessionRunResult | None = None
    pending_user_input: dict[str, Any] | None = None


APPROVAL_CONTINUATION_RETRY_WARNING = (
    "The model provider may already have produced or billed the missing "
    "response. This authorization permits one new continuation attempt; it "
    "does not re-run the approved tool."
)

APPROVED_TOOL_RESULT_RECONCILIATION_WARNING = (
    "The approved tool may already have changed local or external state. "
    "This operation records only an operator-verified result; it does not "
    "execute the approved tool or replay any sibling tool calls. The original "
    "outcomes of sibling calls remain unknown. The supplied result will be "
    "sent to the model when the job is resumed."
)


@dataclass(slots=True)
class ContinuationRetryAuthorization:
    approval_id: str
    job_id: str
    session_name: str
    durable_run: DurableAgentRun
    status: str = "ready_for_retry"
    warning: str = APPROVAL_CONTINUATION_RETRY_WARNING


@dataclass(slots=True)
class ToolResultReconciliationAuthorization:
    approval_id: str
    job_id: str
    session_name: str
    durable_run: DurableAgentRun
    status: str = "result_confirmed"
    warning: str = APPROVED_TOOL_RESULT_RECONCILIATION_WARNING


class ApprovalResumeService:
    """Own approval transitions and exact, durable tool-call resumption."""

    def __init__(
        self,
        *,
        approval_store: ApprovalRequestStore,
        durable_run_store: DurableRunStore,
        session_runner: SessionAgentRunner,
    ) -> None:
        self._approval_store = approval_store
        self._durable_run_store = durable_run_store
        self._session_runner = session_runner

    async def list_requests(
        self,
        *,
        owner_user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        return await self._approval_store.list_requests(
            user_id=owner_user_id,
            session_name=session_name,
            status=status,
            limit=limit,
        )

    async def get_owned(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
    ) -> ApprovalRequest:
        approval = await self._approval_store.get(
            approval_id,
            user_id=owner_user_id,
        )
        if approval is None:
            raise ApprovalValidationError("Approval request was not found.")
        return approval

    async def has_persisted_pending_action(
        self,
        approval: ApprovalRequest,
    ) -> bool:
        return await self._session_runner.has_persisted_pending_approval(
            approval.session_name,
            approval=approval,
        )

    async def approve(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        await self.get_owned(approval_id, owner_user_id=owner_user_id)
        return await self._approval_store.approve(
            approval_id,
            actor_user_id=owner_user_id,
            actor_role=actor_role,
        )

    async def reject(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        await self.get_owned(approval_id, owner_user_id=owner_user_id)
        return await self._approval_store.reject(
            approval_id,
            actor_user_id=owner_user_id,
            actor_role=actor_role,
        )

    async def invalidate_orphaned(
        self,
        approval: ApprovalRequest,
    ) -> ApprovalRequest:
        return await self._approval_store.invalidate_orphaned(
            approval.approval_id,
            user_id=approval.user_id,
        )

    async def authorize_unreceipted_continuation_retry(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        session_name: str,
        job_id: str,
        acknowledge_unreceipted_continuation: bool,
    ) -> ContinuationRetryAuthorization:
        if not acknowledge_unreceipted_continuation:
            raise ApprovalValidationError(
                "Explicit acknowledgement of the unreceipted continuation "
                "risk is required."
            )
        if str(actor_role or "").strip().lower() not in {"operator", "admin"}:
            raise ApprovalValidationError("Operator or admin access is required.")

        approval = await self.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        _validate_resume_scope(
            approval,
            session_name=session_name,
            job_id=job_id,
        )
        if approval.status != "consumed":
            raise ApprovalValidationError(
                f"Approval is {approval.status}, not consumed."
            )

        tool_run = await self._durable_run_store.get(
            _durable_run_id(approval.approval_id),
            owner_user_id=approval.user_id,
        )
        if tool_run is None:
            raise ApprovalValidationError("Approved-tool durable run was not found.")
        _validate_existing_run(tool_run, approval)
        if tool_run.status != "completed" or tool_run.steps[0].status != "completed":
            raise ApprovalValidationError(
                "Approved-tool durable run is not completed."
            )
        tool_dispatch = (
            await self._session_runner.recover_checkpointed_approved_tool(
                approval.session_name,
                approval=approval,
            )
        )
        if tool_dispatch is None:
            raise ApprovalValidationError(
                "Approved-tool checkpoint is missing; continuation retry is blocked."
            )
        expected_tool_result = {
            "tool_call_id": tool_dispatch.tool_call_id,
            "result_sha256": tool_dispatch.result_sha256,
        }
        if tool_run.steps[0].result != expected_tool_result:
            raise ApprovalValidationError(
                "Approved-tool checkpoint does not match the durable result."
            )

        continuation_checkpoint = (
            await self._session_runner.recover_checkpointed_continuation(
                approval.session_name,
                approval=approval,
            )
        )
        if continuation_checkpoint is not None:
            raise ApprovalValidationError(
                "A continuation checkpoint exists; resume it instead of "
                "authorizing a retry."
            )

        run = await self._durable_run_store.get(
            _continuation_run_id(approval.approval_id),
            owner_user_id=approval.user_id,
        )
        if run is None:
            raise ApprovalValidationError("Continuation durable run was not found.")
        _validate_existing_continuation_run(run, approval)
        step = run.steps[0]
        if (
            run.status == "pending"
            and step.status == "pending"
            and step.reconciled
        ):
            return ContinuationRetryAuthorization(
                approval_id=approval.approval_id,
                job_id=approval.run_id,
                session_name=approval.session_name,
                durable_run=run,
            )
        if run.status != "unconfirmed" or step.status != "unconfirmed":
            raise ApprovalValidationError(
                "Continuation is not in the unconfirmed state."
            )

        reconciled = await self._durable_run_store.reconcile_step(
            run.run_id,
            step.step_id,
            owner_user_id=approval.user_id,
            resolution="retry",
        )
        return ContinuationRetryAuthorization(
            approval_id=approval.approval_id,
            job_id=approval.run_id,
            session_name=approval.session_name,
            durable_run=reconciled,
        )

    async def reconcile_unreceipted_tool_result(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        session_name: str,
        job_id: str,
        acknowledge_tool_result_is_verified: bool,
        result_content: str,
        trace_run_id: str | None = None,
    ) -> ToolResultReconciliationAuthorization:
        if not acknowledge_tool_result_is_verified:
            raise ApprovalValidationError(
                "Explicit acknowledgement of the verified tool result is required."
            )
        if str(actor_role or "").strip().lower() not in {"operator", "admin"}:
            raise ApprovalValidationError("Operator or admin access is required.")

        approval = await self.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        _validate_resume_scope(
            approval,
            session_name=session_name,
            job_id=job_id,
        )
        if approval.status != "consumed":
            raise ApprovalValidationError(
                f"Approval is {approval.status}, not consumed."
            )

        run = await self._durable_run_store.get(
            _durable_run_id(approval.approval_id),
            owner_user_id=approval.user_id,
        )
        if run is None:
            raise ApprovalValidationError("Approved-tool durable run was not found.")
        _validate_existing_run(run, approval)

        continuation_checkpoint = (
            await self._session_runner.recover_checkpointed_continuation(
                approval.session_name,
                approval=approval,
            )
        )
        if continuation_checkpoint is not None:
            raise ApprovalValidationError(
                "A continuation checkpoint exists; manual tool-result "
                "reconciliation is no longer allowed."
            )
        continuation_run = await self._durable_run_store.get(
            _continuation_run_id(approval.approval_id),
            owner_user_id=approval.user_id,
        )
        if continuation_run is not None:
            _validate_existing_continuation_run(continuation_run, approval)
            raise ApprovalValidationError(
                "A continuation durable run exists; manual tool-result "
                "reconciliation is no longer allowed."
            )

        manual_dispatch = (
            await self._session_runner.recover_manual_reconciled_approved_tool(
                approval.session_name,
                approval=approval,
                expected_result_content=result_content,
            )
        )
        if manual_dispatch is not None:
            reconciled = await self._confirm_manual_tool_result(
                run,
                approval=approval,
                dispatch=manual_dispatch,
            )
            return ToolResultReconciliationAuthorization(
                approval_id=approval.approval_id,
                job_id=approval.run_id,
                session_name=approval.session_name,
                durable_run=reconciled,
            )

        natural_checkpoint = (
            await self._session_runner.recover_checkpointed_approved_tool(
                approval.session_name,
                approval=approval,
            )
        )
        if natural_checkpoint is not None:
            raise ApprovalValidationError(
                "An approved-tool checkpoint exists; resume the job instead of "
                "overwriting its result."
            )

        step = run.steps[0]
        if run.status != "unconfirmed" or step.status != "unconfirmed":
            raise ApprovalValidationError(
                "Approved-tool execution is not in the unconfirmed state."
            )
        dispatch = await self._session_runner.checkpoint_reconciled_approved_tool(
            approval.session_name,
            approval=approval,
            result_content=result_content,
            trace_run_id=trace_run_id,
        )
        reconciled = await self._confirm_manual_tool_result(
            run,
            approval=approval,
            dispatch=dispatch,
        )
        return ToolResultReconciliationAuthorization(
            approval_id=approval.approval_id,
            job_id=approval.run_id,
            session_name=approval.session_name,
            durable_run=reconciled,
        )

    async def resume(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        session_name: str,
        job_id: str,
        route_mode: str,
        response_language_message: str | None = None,
        trace_run_id: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        provider=None,
        privacy_mode: bool = False,
        allow_system_tools: bool = False,
    ) -> ApprovalResumeOutcome:
        approval = await self.get_owned(
            approval_id,
            owner_user_id=owner_user_id,
        )
        _validate_resume_scope(
            approval,
            session_name=session_name,
            job_id=job_id,
        )
        if approval.status not in {"approved", "consumed"}:
            raise ApprovalValidationError(
                f"Approval is {approval.status}, not approved."
            )

        context = ToolExecutionContext(
            user_id=owner_user_id,
            access_role=actor_role,
            session_name=session_name,
            run_id=job_id,
            route_mode=route_mode,
            privacy_mode=privacy_mode,
            allow_system_tools=allow_system_tools,
        )
        run = await self._ensure_run(approval)
        dispatch_holder: dict[str, ApprovedToolDispatch] = {}
        checkpointed_dispatch = (
            await self._session_runner.recover_checkpointed_approved_tool(
                approval.session_name,
                approval=approval,
            )
        )

        async def approval_checker(
            _run: DurableAgentRun,
            _step,
        ) -> bool:
            current = await self._approval_store.get(
                approval.approval_id,
                user_id=approval.user_id,
            )
            return bool(
                current is not None
                and current.status == "approved"
                and _approval_scope_tuple(current)
                == _approval_scope_tuple(approval)
            )

        async def execute_step(_run: DurableAgentRun, step):
            expected_payload = _approval_step_payload(approval)
            if step.payload != expected_payload:
                raise RuntimeError("Durable approval step payload does not match")
            dispatch = await self._session_runner.execute_approved_tool(
                session_name,
                approval=approval,
                execution_context=context,
                trace_run_id=trace_run_id,
            )
            dispatch_holder["value"] = dispatch
            return {
                "tool_call_id": dispatch.tool_call_id,
                "result_sha256": dispatch.result_sha256,
            }

        engine = DurableRunEngine(
            self._durable_run_store,
            execute_step=execute_step,
            approval_checker=approval_checker,
        )
        if checkpointed_dispatch is not None:
            dispatch_holder["value"] = checkpointed_dispatch
            if run.status != "completed":
                run = await self._confirm_checkpointed_tool_dispatch(
                    run,
                    approval=approval,
                    dispatch=checkpointed_dispatch,
                )
        run = await engine.execute(run.run_id, owner_user_id=owner_user_id)
        if run.status != "completed":
            raise ApprovalValidationError(
                f"Durable approval run is {run.status}, not completed."
            )

        dispatch = dispatch_holder.get("value")
        if dispatch is not None and dispatch.status != "completed":
            return ApprovalResumeOutcome(
                approval=approval,
                durable_run=run,
                status=dispatch.status,
                pending_user_input=dict(dispatch.pending_user_input),
            )

        checkpointed_continuation = (
            await self._session_runner.recover_checkpointed_continuation(
                approval.session_name,
                approval=approval,
                trace_run_id=trace_run_id,
            )
        )
        pending_approval = await self._next_pending_approval(
            owner_user_id=owner_user_id,
            session_name=session_name,
            job_id=job_id,
            excluding_approval_id=approval.approval_id,
        )
        if pending_approval is not None and checkpointed_continuation is None:
            return ApprovalResumeOutcome(
                approval=approval,
                durable_run=run,
                status="waiting_for_approval",
                pending_user_input={
                    "approval_id": pending_approval.approval_id,
                    "tool_name": pending_approval.tool_name,
                },
            )

        continuation_run, execution = await self._run_continuation(
            approval=approval,
            context=context,
            dispatch=dispatch,
            response_language_message=response_language_message,
            trace_run_id=trace_run_id,
            temperature=temperature,
            max_tokens=max_tokens,
            provider=provider,
        )
        del continuation_run
        if execution.agent_result.status == "waiting_for_approval":
            next_approval = await self._next_pending_approval(
                owner_user_id=owner_user_id,
                session_name=session_name,
                job_id=job_id,
                excluding_approval_id=approval.approval_id,
            )
            if next_approval is None:
                raise RuntimeError(
                    "Continuation is waiting for an approval that was not persisted"
                )
            execution.agent_result.pending_user_input = {
                "approval_id": next_approval.approval_id,
                "tool_name": next_approval.tool_name,
            }
        return ApprovalResumeOutcome(
            approval=approval,
            durable_run=run,
            status=execution.agent_result.status,
            execution=execution,
            pending_user_input=dict(
                execution.agent_result.pending_user_input or {}
            ),
        )

    async def _confirm_checkpointed_tool_dispatch(
        self,
        run: DurableAgentRun,
        *,
        approval: ApprovalRequest,
        dispatch: ApprovedToolDispatch,
    ) -> DurableAgentRun:
        result = {
            "tool_call_id": dispatch.tool_call_id,
            "result_sha256": dispatch.result_sha256,
        }
        step = run.steps[0]
        if step.status == "running":

            async def reject_unexpected_execution(_run, _step):
                raise RuntimeError(
                    "Approved tool checkpoint recovery must not execute the tool again"
                )

            probe = DurableRunEngine(
                self._durable_run_store,
                execute_step=reject_unexpected_execution,
                claim_wait_seconds=0.1,
            )
            try:
                run = await probe.execute(
                    run.run_id,
                    owner_user_id=approval.user_id,
                )
            except DurableRunLeaseConflict as exc:
                raise ApprovalValidationError(
                    "Approved tool checkpoint is waiting for its previous lease "
                    "to expire; retry shortly."
                ) from exc
            except DurableRunReconciliationRequired:
                recovered = await self._durable_run_store.get(
                    run.run_id,
                    owner_user_id=approval.user_id,
                )
                if recovered is None:
                    raise RuntimeError("Durable approved-tool run disappeared")
                run = recovered
            step = run.steps[0]

        if step.status == "completed":
            if step.result != result:
                raise RuntimeError(
                    "Durable approved-tool result does not match its checkpoint"
                )
            return run
        if step.status != "unconfirmed":
            raise ApprovalValidationError(
                "Approved tool checkpoint cannot reconcile the durable step "
                f"from status {step.status}."
            )
        return await self._durable_run_store.reconcile_step(
            run.run_id,
            step.step_id,
            owner_user_id=approval.user_id,
            resolution="completed",
            result=result,
        )

    async def _confirm_manual_tool_result(
        self,
        run: DurableAgentRun,
        *,
        approval: ApprovalRequest,
        dispatch: ApprovedToolDispatch,
    ) -> DurableAgentRun:
        result = {
            "tool_call_id": dispatch.tool_call_id,
            "result_sha256": dispatch.result_sha256,
        }
        step = run.steps[0]
        if step.status == "completed":
            if not step.reconciled or step.result != result:
                raise ApprovalValidationError(
                    "Approved-tool durable result is not the recorded manual "
                    "reconciliation."
                )
            return run
        if run.status != "unconfirmed" or step.status != "unconfirmed":
            raise ApprovalValidationError(
                "Approved-tool durable step cannot accept a manual result from "
                f"status {step.status}."
            )
        return await self._durable_run_store.reconcile_step(
            run.run_id,
            step.step_id,
            owner_user_id=approval.user_id,
            resolution="completed",
            result=result,
        )

    async def _run_continuation(
        self,
        *,
        approval: ApprovalRequest,
        context: ToolExecutionContext,
        dispatch: ApprovedToolDispatch | None,
        response_language_message: str | None,
        trace_run_id: str | None,
        temperature: float | None,
        max_tokens: int | None,
        provider,
    ) -> tuple[DurableAgentRun, SessionRunResult]:
        run = await self._ensure_continuation_run(approval)
        execution_holder: dict[str, SessionRunResult] = {}
        checkpointed_execution = (
            await self._session_runner.recover_checkpointed_continuation(
                approval.session_name,
                approval=approval,
                trace_run_id=trace_run_id,
            )
        )

        async def execute_step(_run: DurableAgentRun, step):
            if step.payload != {"approval_ref": approval.approval_id}:
                raise RuntimeError(
                    "Durable continuation payload does not match approval"
                )
            execution = await self._session_runner.continue_after_approved_tool(
                approval.session_name,
                approval=approval,
                execution_context=context,
                dispatch=dispatch,
                transient_system_messages=(
                    [response_language_message]
                    if response_language_message
                    and response_language_message.strip()
                    else None
                ),
                temperature=temperature,
                max_tokens=max_tokens,
                trace_run_id=trace_run_id,
                provider=provider,
            )
            execution_holder["value"] = execution
            return _continuation_step_result(execution)

        engine = DurableRunEngine(
            self._durable_run_store,
            execute_step=execute_step,
        )
        if checkpointed_execution is not None and run.status != "completed":
            run = await self._confirm_checkpointed_continuation(
                run,
                approval=approval,
                result=_continuation_step_result(checkpointed_execution),
            )
            execution_holder["value"] = checkpointed_execution
        run = await engine.execute(
            run.run_id,
            owner_user_id=approval.user_id,
        )
        if run.status != "completed":
            raise RuntimeError(
                f"Durable continuation run is {run.status}, not completed"
            )
        execution = execution_holder.get("value")
        if execution is not None:
            return run, execution

        result = run.steps[0].result
        if not isinstance(result, dict):
            raise RuntimeError("Durable continuation result is invalid")
        response_sha256 = str(result.get("response_sha256", "")).strip()
        status = str(result.get("status", "")).strip() or "completed"
        try:
            steps = int(result.get("steps", 1))
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Durable continuation step count is invalid") from exc
        execution = await self._session_runner.recover_completed_continuation(
            approval.session_name,
            response_sha256=response_sha256,
            status=status,
            steps=steps,
            trace_run_id=trace_run_id,
        )
        return run, execution

    async def _confirm_checkpointed_continuation(
        self,
        run: DurableAgentRun,
        *,
        approval: ApprovalRequest,
        result: dict[str, Any],
    ) -> DurableAgentRun:
        step = run.steps[0]
        if step.status == "running":
            async def reject_unexpected_execution(_run, _step):
                raise RuntimeError(
                    "Checkpoint recovery must not execute the model again"
                )

            probe = DurableRunEngine(
                self._durable_run_store,
                execute_step=reject_unexpected_execution,
                claim_wait_seconds=0.1,
            )
            try:
                run = await probe.execute(
                    run.run_id,
                    owner_user_id=approval.user_id,
                )
            except DurableRunLeaseConflict as exc:
                raise ApprovalValidationError(
                    "Continuation checkpoint is waiting for its previous lease "
                    "to expire; retry shortly."
                ) from exc
            except DurableRunReconciliationRequired:
                recovered = await self._durable_run_store.get(
                    run.run_id,
                    owner_user_id=approval.user_id,
                )
                if recovered is None:
                    raise RuntimeError("Durable continuation run disappeared")
                run = recovered
            step = run.steps[0]

        if step.status == "completed":
            return run
        if step.status != "unconfirmed":
            raise ApprovalValidationError(
                "Continuation checkpoint cannot reconcile the durable step "
                f"from status {step.status}."
            )
        return await self._durable_run_store.reconcile_step(
            run.run_id,
            step.step_id,
            owner_user_id=approval.user_id,
            resolution="completed",
            result=result,
        )

    async def _ensure_run(
        self,
        approval: ApprovalRequest,
    ) -> DurableAgentRun:
        run_id = _durable_run_id(approval.approval_id)
        existing = await self._durable_run_store.get(
            run_id,
            owner_user_id=approval.user_id,
        )
        if existing is not None:
            _validate_existing_run(existing, approval)
            return existing
        try:
            return await self._durable_run_store.create(
                owner_user_id=approval.user_id,
                session_name=approval.session_name,
                run_id=run_id,
                metadata={
                    "job_ref": approval.run_id,
                    "approval_ref": approval.approval_id,
                },
                steps=[
                    RunStepDefinition(
                        step_id="execute-approved-tool",
                        kind="tool_execute",
                        payload=_approval_step_payload(approval),
                        idempotency_key=approval.approval_id,
                        requires_approval=True,
                        approval_id=approval.approval_id,
                        side_effect=True,
                    )
                ],
            )
        except ValueError:
            existing = await self._durable_run_store.get(
                run_id,
                owner_user_id=approval.user_id,
            )
            if existing is None:
                raise
            _validate_existing_run(existing, approval)
            return existing

    async def _ensure_continuation_run(
        self,
        approval: ApprovalRequest,
    ) -> DurableAgentRun:
        run_id = _continuation_run_id(approval.approval_id)
        existing = await self._durable_run_store.get(
            run_id,
            owner_user_id=approval.user_id,
        )
        if existing is not None:
            _validate_existing_continuation_run(existing, approval)
            return existing
        try:
            return await self._durable_run_store.create(
                owner_user_id=approval.user_id,
                session_name=approval.session_name,
                run_id=run_id,
                metadata={
                    "job_ref": approval.run_id,
                    "approval_ref": approval.approval_id,
                    "phase": "continuation",
                },
                steps=[
                    RunStepDefinition(
                        step_id="continue-model",
                        kind="model",
                        payload={"approval_ref": approval.approval_id},
                        idempotency_key=(
                            f"{approval.approval_id}:continuation"
                        ),
                        side_effect=True,
                    )
                ],
            )
        except ValueError:
            existing = await self._durable_run_store.get(
                run_id,
                owner_user_id=approval.user_id,
            )
            if existing is None:
                raise
            _validate_existing_continuation_run(existing, approval)
            return existing

    async def _next_pending_approval(
        self,
        *,
        owner_user_id: str,
        session_name: str,
        job_id: str,
        excluding_approval_id: str,
    ) -> ApprovalRequest | None:
        requests = await self._approval_store.list_requests(
            user_id=owner_user_id,
            session_name=session_name,
            status="pending",
            limit=100,
        )
        for request in requests:
            if (
                request.run_id == job_id
                and request.approval_id != excluding_approval_id
                and await self._session_runner.has_persisted_pending_approval(
                    request.session_name,
                    approval=request,
                )
            ):
                return request
        return None


def _durable_run_id(approval_id: str) -> str:
    return f"approval-{approval_id}"


def _continuation_run_id(approval_id: str) -> str:
    return f"approval-continuation-{approval_id}"


def _continuation_step_result(
    execution: SessionRunResult,
) -> dict[str, Any]:
    return {
        "response_sha256": continuation_response_sha256(
            execution.agent_result.response.message
        ),
        "status": execution.agent_result.status,
        "steps": execution.agent_result.steps,
    }


def _approval_step_payload(approval: ApprovalRequest) -> dict[str, str]:
    return {
        "tool_call_id": approval.tool_call_id,
        "tool_name": approval.tool_name,
        "arguments_sha256": approval.arguments_sha256,
    }


def _approval_scope_tuple(approval: ApprovalRequest) -> tuple[str, ...]:
    return (
        approval.user_id,
        approval.session_name,
        approval.run_id,
        approval.step_id,
        approval.tool_call_id,
        approval.tool_name,
        approval.arguments_sha256,
    )


def _validate_resume_scope(
    approval: ApprovalRequest,
    *,
    session_name: str,
    job_id: str,
) -> None:
    if approval.session_name != session_name or approval.run_id != job_id:
        raise ApprovalValidationError(
            "Approval does not belong to the requested job and session."
        )


def _validate_existing_run(
    run: DurableAgentRun,
    approval: ApprovalRequest,
) -> None:
    if run.session_name != approval.session_name:
        raise ApprovalValidationError("Durable run session does not match approval.")
    if run.metadata != {
        "job_ref": approval.run_id,
        "approval_ref": approval.approval_id,
    }:
        raise ApprovalValidationError("Durable run metadata does not match approval.")
    if len(run.steps) != 1:
        raise ApprovalValidationError("Durable approval run has invalid steps.")
    step = run.steps[0]
    if (
        step.step_id != "execute-approved-tool"
        or step.kind != "tool_execute"
        or step.payload != _approval_step_payload(approval)
        or step.idempotency_key != approval.approval_id
        or not step.requires_approval
        or step.approval_id != approval.approval_id
        or not step.side_effect
    ):
        raise ApprovalValidationError(
            "Durable approval step does not match the approved tool call."
        )


def _validate_existing_continuation_run(
    run: DurableAgentRun,
    approval: ApprovalRequest,
) -> None:
    if run.session_name != approval.session_name:
        raise ApprovalValidationError(
            "Durable continuation session does not match approval."
        )
    if run.metadata != {
        "job_ref": approval.run_id,
        "approval_ref": approval.approval_id,
        "phase": "continuation",
    }:
        raise ApprovalValidationError(
            "Durable continuation metadata does not match approval."
        )
    if len(run.steps) != 1:
        raise ApprovalValidationError(
            "Durable continuation run has invalid steps."
        )
    step = run.steps[0]
    if (
        step.step_id != "continue-model"
        or step.kind != "model"
        or step.payload != {"approval_ref": approval.approval_id}
        or step.idempotency_key != f"{approval.approval_id}:continuation"
        or step.requires_approval
        or step.approval_id
        or not step.side_effect
    ):
        raise ApprovalValidationError(
            "Durable continuation step does not match approval."
        )


__all__ = [
    "ApprovalResumeOutcome",
    "ApprovalResumeService",
]
