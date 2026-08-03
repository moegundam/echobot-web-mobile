from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from ...models import FileInput, ImageInput
from ...tools import ApprovalRequest
from ...orchestration import (
    ContinuationRetryAuthorization,
    ConversationCoordinator,
    ConversationJob,
    OrchestratedTurnResult,
    RouteMode,
    ToolResultReconciliationAuthorization,
)


StreamCallback = Callable[[str], Awaitable[None]]


class ChatService:
    def __init__(
        self,
        coordinator: ConversationCoordinator,
    ) -> None:
        self._coordinator = coordinator

    async def run_prompt(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls: list[ImageInput] | None = None,
        file_attachments: list[FileInput] | None = None,
        role_name: str | None = None,
        route_mode: RouteMode | None = None,
        response_language: str | None = None,
        actor_user_id: str = "local",
        actor_role: str = "user",
    ) -> OrchestratedTurnResult:
        result = await self._coordinator.handle_user_turn(
            session_name,
            prompt,
            image_urls=image_urls,
            file_attachments=file_attachments,
            role_name=role_name,
            route_mode=route_mode,
            response_language=response_language,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
        )
        return result

    async def run_prompt_stream(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls: list[ImageInput] | None = None,
        file_attachments: list[FileInput] | None = None,
        role_name: str | None = None,
        route_mode: RouteMode | None = None,
        on_chunk: StreamCallback | None = None,
        response_language: str | None = None,
        actor_user_id: str = "local",
        actor_role: str = "user",
    ) -> OrchestratedTurnResult:
        result = await self._coordinator.handle_user_turn_stream(
            session_name,
            prompt,
            image_urls=image_urls,
            file_attachments=file_attachments,
            role_name=role_name,
            route_mode=route_mode,
            on_chunk=on_chunk,
            response_language=response_language,
            actor_user_id=actor_user_id,
            actor_role=actor_role,
        )
        return result

    async def set_role(
        self,
        session_name: str,
        role_name: str,
    ):
        session = await self._coordinator.set_session_role(session_name, role_name)
        return session

    async def current_role_name(self, session_name: str) -> str:
        return await self._coordinator.current_role_name(session_name)

    async def set_route_mode(
        self,
        session_name: str,
        route_mode: RouteMode,
    ):
        session = await self._coordinator.set_session_route_mode(
            session_name,
            route_mode,
        )
        return session

    async def current_route_mode(self, session_name: str) -> RouteMode:
        return await self._coordinator.current_route_mode(session_name)

    def available_roles(self) -> list[str]:
        return self._coordinator.available_roles()

    async def get_job(self, job_id: str) -> ConversationJob | None:
        return await self._coordinator.get_job(job_id)

    async def list_jobs(
        self,
        *,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[ConversationJob]:
        return await self._coordinator.list_jobs(
            session_name=session_name,
            status=status,
            limit=limit,
        )

    async def get_job_trace(
        self,
        job_id: str,
    ) -> tuple[ConversationJob | None, list[dict[str, Any]]]:
        return await self._coordinator.get_job_trace(job_id)

    async def cancel_job(self, job_id: str) -> ConversationJob | None:
        return await self._coordinator.cancel_job(job_id)

    async def retry_job(self, job_id: str) -> OrchestratedTurnResult:
        result = await self._coordinator.retry_job(job_id)
        return result

    async def list_tool_approvals(
        self,
        *,
        owner_user_id: str,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[ApprovalRequest]:
        return await self._coordinator.list_tool_approvals(
            owner_user_id=owner_user_id,
            session_name=session_name,
            status=status,
            limit=limit,
        )

    async def approve_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ApprovalRequest:
        return await self._coordinator.approve_tool_approval(
            approval_id,
            owner_user_id=owner_user_id,
            actor_role=actor_role,
        )

    async def reject_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        return await self._coordinator.reject_tool_approval(
            approval_id,
            owner_user_id=owner_user_id,
            actor_role=actor_role,
        )

    async def resume_tool_approval(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
    ) -> ConversationJob:
        return await self._coordinator.resume_tool_approval(
            approval_id,
            owner_user_id=owner_user_id,
            actor_role=actor_role,
        )

    async def reconcile_unreceipted_continuation_retry(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_unreceipted_continuation: bool,
    ) -> tuple[ContinuationRetryAuthorization, ConversationJob]:
        return await self._coordinator.reconcile_unreceipted_continuation_retry(
            approval_id,
            owner_user_id=owner_user_id,
            actor_role=actor_role,
            acknowledge_unreceipted_continuation=(
                acknowledge_unreceipted_continuation
            ),
        )

    async def reconcile_unreceipted_tool_result(
        self,
        approval_id: str,
        *,
        owner_user_id: str,
        actor_role: str,
        acknowledge_tool_result_is_verified: bool,
        result_content: str,
    ) -> tuple[ToolResultReconciliationAuthorization, ConversationJob]:
        return await self._coordinator.reconcile_unreceipted_tool_result(
            approval_id,
            owner_user_id=owner_user_id,
            actor_role=actor_role,
            acknowledge_tool_result_is_verified=(
                acknowledge_tool_result_is_verified
            ),
            result_content=result_content,
        )
