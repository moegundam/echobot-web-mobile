from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...orchestration import DurableRunLeaseConflict
from ...tools import ApprovalValidationError
from ..auth import AccessRole
from ..mappers import (
    chat_job_response_from_job,
    tool_approval_model_from_request,
)
from ..schemas import (
    ChatJobResponse,
    ToolApprovalActionRequest,
    ToolApprovalContinuationRetryRequest,
    ToolApprovalContinuationRetryResponse,
    ToolApprovalContinuationWarningModel,
    ToolApprovalModel,
    ToolApprovalResultReconciliationRequest,
    ToolApprovalResultReconciliationResponse,
    ToolApprovalResultReconciliationWarningModel,
    ToolApprovalsResponse,
)
from ..state import (
    get_app_runtime,
    get_request_access_role,
    require_operator_user,
)


router = APIRouter(
    prefix="/tool-approvals",
    tags=["tool-approvals"],
    dependencies=[Depends(require_operator_user)],
)


def _require_json_request(request: Request) -> None:
    _require_json_content_type(request)


@router.get("", response_model=ToolApprovalsResponse)
async def list_tool_approvals(
    session_name: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    runtime=Depends(get_app_runtime),
) -> ToolApprovalsResponse:
    try:
        approvals = await runtime.chat_service.list_tool_approvals(
            owner_user_id=runtime.context.owner_user_id,
            session_name=session_name,
            status=status,
            limit=limit,
        )
    except RuntimeError as exc:
        if "unavailable" not in str(exc).lower():
            raise
        raise HTTPException(status_code=503, detail="Tool approvals are unavailable") from exc
    return ToolApprovalsResponse(
        approvals=[
            tool_approval_model_from_request(approval)
            for approval in approvals
        ]
    )


@router.post("/{approval_id}/approve", response_model=ToolApprovalModel)
async def approve_tool_approval(
    approval_id: str,
    request: Request,
    payload: ToolApprovalActionRequest | None = None,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> ToolApprovalModel:
    del payload
    _require_json_content_type(request)
    try:
        approval = await runtime.chat_service.approve_tool_approval(
            approval_id,
            owner_user_id=runtime.context.owner_user_id,
            actor_role=access_role.value,
        )
    except (ApprovalValidationError, ValueError, RuntimeError) as exc:
        raise _approval_http_error(exc) from exc
    return tool_approval_model_from_request(approval)


@router.post("/{approval_id}/reject", response_model=ChatJobResponse)
async def reject_tool_approval(
    approval_id: str,
    request: Request,
    payload: ToolApprovalActionRequest | None = None,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> ChatJobResponse:
    del payload
    _require_json_content_type(request)
    try:
        job = await runtime.chat_service.reject_tool_approval(
            approval_id,
            owner_user_id=runtime.context.owner_user_id,
            actor_role=access_role.value,
        )
    except (ApprovalValidationError, ValueError, RuntimeError) as exc:
        raise _approval_http_error(exc) from exc
    return chat_job_response_from_job(job)


@router.post("/{approval_id}/resume", response_model=ChatJobResponse)
async def resume_tool_approval(
    approval_id: str,
    request: Request,
    payload: ToolApprovalActionRequest | None = None,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> ChatJobResponse:
    del payload
    _require_json_content_type(request)
    try:
        job = await runtime.chat_service.resume_tool_approval(
            approval_id,
            owner_user_id=runtime.context.owner_user_id,
            actor_role=access_role.value,
        )
    except (ApprovalValidationError, ValueError, RuntimeError) as exc:
        raise _approval_http_error(exc) from exc
    return chat_job_response_from_job(job)


@router.post(
    "/{approval_id}/continuation/reconcile-retry",
    response_model=ToolApprovalContinuationRetryResponse,
)
async def reconcile_unreceipted_continuation_retry(
    approval_id: str,
    payload: ToolApprovalContinuationRetryRequest,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
    _content_type: None = Depends(_require_json_request),
) -> ToolApprovalContinuationRetryResponse:
    del _content_type
    try:
        authorization, job = (
            await runtime.chat_service.reconcile_unreceipted_continuation_retry(
                approval_id,
                owner_user_id=runtime.context.owner_user_id,
                actor_role=access_role.value,
                acknowledge_unreceipted_continuation=(
                    payload.acknowledge_unreceipted_continuation
                ),
            )
        )
    except (ApprovalValidationError, ValueError, RuntimeError) as exc:
        raise _approval_http_error(exc) from exc
    return ToolApprovalContinuationRetryResponse(
        approval_id=authorization.approval_id,
        job_id=authorization.job_id,
        continuation_run_id=authorization.durable_run.run_id,
        job=chat_job_response_from_job(job),
        warning=ToolApprovalContinuationWarningModel(
            message=authorization.warning,
        ),
    )


@router.post(
    "/{approval_id}/tool/reconcile-result",
    response_model=ToolApprovalResultReconciliationResponse,
)
async def reconcile_unreceipted_tool_result(
    approval_id: str,
    payload: ToolApprovalResultReconciliationRequest,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
    _content_type: None = Depends(_require_json_request),
) -> ToolApprovalResultReconciliationResponse:
    del _content_type
    try:
        authorization, job = (
            await runtime.chat_service.reconcile_unreceipted_tool_result(
                approval_id,
                owner_user_id=runtime.context.owner_user_id,
                actor_role=access_role.value,
                acknowledge_tool_result_is_verified=(
                    payload.acknowledge_tool_result_is_verified
                ),
                result_content=payload.result_content,
            )
        )
    except (ApprovalValidationError, ValueError, RuntimeError) as exc:
        raise _approval_http_error(exc) from exc
    return ToolApprovalResultReconciliationResponse(
        approval_id=authorization.approval_id,
        job_id=authorization.job_id,
        approved_tool_run_id=authorization.durable_run.run_id,
        job=chat_job_response_from_job(job),
        warning=ToolApprovalResultReconciliationWarningModel(
            message=authorization.warning,
        ),
    )


def _approval_http_error(exc: Exception) -> HTTPException:
    detail = str(exc)
    lowered = detail.casefold()
    if "not found" in lowered:
        return HTTPException(status_code=404, detail=detail)
    if "requires an admin" in lowered or "operator or admin" in lowered:
        return HTTPException(status_code=403, detail=detail)
    if isinstance(exc, DurableRunLeaseConflict):
        return HTTPException(status_code=423, detail=detail)
    if isinstance(exc, RuntimeError) and "unavailable" in lowered:
        return HTTPException(status_code=503, detail=detail)
    return HTTPException(status_code=409, detail=detail)


def _require_json_content_type(request: Request) -> None:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
    if content_type != "application/json":
        raise HTTPException(
            status_code=415,
            detail="Content-Type must be application/json",
        )


__all__ = ["router"]
