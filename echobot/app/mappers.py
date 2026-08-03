from __future__ import annotations

from ..models import LLMMessage, normalize_message_content
from ..orchestration import (
    ConversationJob,
    role_name_from_metadata,
    route_mode_from_metadata,
)
from ..runtime.sessions import ChatSession, SessionInfo
from ..tools import ApprovalRequest
from .schemas import (
    ChatJobResponse,
    ChatJobSummaryModel,
    MessageModel,
    SessionDetailModel,
    SessionSummaryModel,
    ToolCallModel,
    ToolApprovalModel,
)
from .session_metadata import (
    channel_integration_id_from_metadata,
    channel_type_from_metadata,
)


def message_model_from_message(
    message: LLMMessage,
    *,
    sanitize_user_content: bool = False,
) -> MessageModel:
    del sanitize_user_content
    content = normalize_message_content(message.content)
    return MessageModel(
        role=message.role,
        content=content,
        name=message.name,
        tool_call_id=message.tool_call_id,
        tool_calls=[
            ToolCallModel(
                id=tool_call.id,
                name=tool_call.name,
                arguments=tool_call.arguments,
            )
            for tool_call in message.tool_calls
        ],
    )


def session_summary_model_from_info(info: SessionInfo) -> SessionSummaryModel:
    return SessionSummaryModel(
        name=info.name,
        message_count=info.message_count,
        updated_at=info.updated_at,
        role_name=role_name_from_metadata(info.metadata),
        route_mode=route_mode_from_metadata(info.metadata),
        channel_type=channel_type_from_metadata(info.metadata),
        channel_integration_id=channel_integration_id_from_metadata(info.metadata),
    )


def session_detail_model_from_session(session: ChatSession) -> SessionDetailModel:
    return SessionDetailModel(
        name=session.name,
        updated_at=session.updated_at,
        compressed_summary=session.compressed_summary,
        role_name=role_name_from_metadata(session.metadata),
        route_mode=route_mode_from_metadata(session.metadata),
        channel_type=channel_type_from_metadata(session.metadata),
        channel_integration_id=channel_integration_id_from_metadata(session.metadata),
        history=[
            message_model_from_message(
                message,
                sanitize_user_content=True,
            )
            for message in session.history
        ],
    )


def chat_job_response_from_job(job: ConversationJob) -> ChatJobResponse:
    response_text = job.final_response or job.immediate_response
    return ChatJobResponse(
        job_id=job.job_id,
        session_name=job.session_name,
        prompt=job.prompt,
        role_name=job.role_name,
        status=job.status,
        attempt=job.attempt,
        retry_of_job_id=job.retry_of_job_id,
        can_retry=job.status in {"failed", "cancelled"},
        response=response_text,
        response_content=job.final_response_content or response_text,
        error=job.error,
        steps=job.steps,
        pending_user_input=job.pending_user_input,
        pending_approval=job.pending_approval,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        updated_at=job.updated_at,
    )


def chat_job_summary_from_job(job: ConversationJob) -> ChatJobSummaryModel:
    return ChatJobSummaryModel(
        job_id=job.job_id,
        session_name=job.session_name,
        prompt=job.prompt,
        role_name=job.role_name,
        status=job.status,
        attempt=job.attempt,
        retry_of_job_id=job.retry_of_job_id,
        can_retry=job.status in {"failed", "cancelled"},
        error=job.error,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        updated_at=job.updated_at,
    )


def tool_approval_model_from_request(
    approval: ApprovalRequest,
) -> ToolApprovalModel:
    return ToolApprovalModel(
        approval_id=approval.approval_id,
        session_name=approval.session_name,
        job_id=approval.run_id,
        tool_name=approval.tool_name,
        status=approval.status,
        required_actor_role=approval.required_actor_role,
        created_at=approval.created_at,
        updated_at=approval.updated_at,
        expires_at=approval.expires_at,
    )
