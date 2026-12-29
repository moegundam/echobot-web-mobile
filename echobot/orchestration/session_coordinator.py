"""Session presentation and role-selection operations for the coordinator."""

from __future__ import annotations

import asyncio

from ..models import LLMMessage
from ..runtime.sessions import ChatSession
from .jobs import JOB_CANCELLED_TEXT
from .roles import RoleCard, role_name_from_metadata, set_role_name
from .route_modes import RouteMode, route_mode_from_metadata


class SessionCoordinatorMixin:
    async def present_scheduled_notification(
        self,
        session_name: str,
        raw_content: str,
    ) -> str:
        content = raw_content.strip()
        if not content:
            return ""

        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return ""
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            role_card = self._resolve_session_role(session)
            turn_runtime = await self._resolve_turn_runtime(
                session.name,
                role_card.name,
            )
            roleplay_engine = self._roleplay_engine.for_turn(
                provider=turn_runtime.roleplay_provider,
                temperature=turn_runtime.temperature,
                max_tokens=turn_runtime.max_tokens,
            )
            final_text = await roleplay_engine.present_scheduled_notification(
                session=session,
                reminder_text=content,
                role_card=role_card,
            )
            if final_text.strip():
                session.history.append(LLMMessage(role="assistant", content=final_text))
                await asyncio.to_thread(self._session_store.save_session, session)
            return final_text

    async def _append_cancelled_message(self, session_name: str) -> str:
        final_text = JOB_CANCELLED_TEXT
        lock = await self._session_lock(session_name)
        async with lock:
            deleted = await self._is_session_deleted(session_name)
            if deleted:
                return ""
            session = await asyncio.to_thread(
                self._session_store.load_or_create_session,
                session_name,
            )
            session.history.append(LLMMessage(role="assistant", content=final_text))
            await asyncio.to_thread(self._session_store.save_session, session)
        return final_text

    def _resolve_turn_role(
        self,
        session: ChatSession,
        role_name: str | None,
    ) -> RoleCard:
        if role_name is not None:
            return self._role_registry.require(role_name)
        return self._resolve_session_role(session)

    def _resolve_session_role(self, session: ChatSession) -> RoleCard:
        role_name = role_name_from_metadata(session.metadata)
        try:
            role_card = self._role_registry.require(role_name)
        except ValueError:
            role_card = self._role_registry.require(None)
        session.metadata = set_role_name(session.metadata, role_card.name)
        return role_card

    def _resolve_turn_route_mode(
        self,
        session: ChatSession,
        route_mode: RouteMode | None,
    ) -> RouteMode:
        if route_mode is not None:
            return route_mode
        return route_mode_from_metadata(session.metadata)

    async def _mark_job_cancelled(self, job_id: str) -> None:
        job = await self._jobs.get(job_id)
        if job is None or job.status != "running":
            return
        await self._jobs.set_cancelled(
            job_id,
            final_response=JOB_CANCELLED_TEXT,
            final_response_content=JOB_CANCELLED_TEXT,
        )
