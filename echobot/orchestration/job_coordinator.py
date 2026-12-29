"""Job query, retry, cancellation, and deletion lifecycle operations."""

from __future__ import annotations

import asyncio
from typing import Any

from ..session_policy import SessionExecutionPolicy
from ..runtime.sessions import normalize_session_name
from .jobs import CompletionCallback, ConversationJob, OrchestratedTurnResult, job_can_retry


class JobCoordinatorMixin:
    async def get_job(self, job_id: str) -> ConversationJob | None:
        job = await self._jobs.get(job_id)
        if job is None:
            return None
        return await self._refresh_job_approval_state(job)

    async def list_jobs(
        self,
        *,
        session_name: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[ConversationJob]:
        candidates = await self._jobs.list_jobs(
            session_name=session_name,
            limit=max(int(limit), 100),
        )
        for job in candidates:
            await self._refresh_job_approval_state(job)
        return await self._jobs.list_jobs(
            session_name=session_name,
            status=status,
            limit=limit,
        )

    async def retry_job(
        self,
        job_id: str,
        *,
        completion_callback: CompletionCallback | None = None,
    ) -> OrchestratedTurnResult:
        job = await self._jobs.get(job_id)
        if job is None:
            raise ValueError(f"任务不存在：{job_id}")
        if not job_can_retry(job):
            raise ValueError("只有失败或已取消的任务可以重试")

        route_mode = (
            job.route_mode
            if job.route_mode in {"auto", "chat_only", "force_agent"}
            else None
        )
        return await self.handle_user_turn(
            job.session_name,
            job.prompt,
            image_urls=job.image_urls,
            file_attachments=job.file_attachments,
            role_name=job.role_name,
            route_mode=route_mode,
            response_language=job.response_language,
            actor_user_id=job.actor_user_id,
            actor_role=job.actor_role,
            completion_callback=completion_callback,
            retry_of_job_id=job.job_id,
            attempt=job.attempt + 1,
            minimum_policy=SessionExecutionPolicy.from_snapshot(
                job.policy_snapshot,
                fail_closed=True,
            ),
        )

    async def get_job_trace(
        self,
        job_id: str,
    ) -> tuple[ConversationJob | None, list[dict[str, Any]]]:
        job = await self.get_job(job_id)
        if job is None:
            return None, []
        if not job.trace_run_id:
            return job, []
        events = await self._agent_runner.load_trace_events(
            job.session_name,
            job.trace_run_id,
        )
        return job, events

    async def cancel_job(self, job_id: str) -> ConversationJob | None:
        job = await self._jobs.get(job_id)
        if job is None:
            return None
        if job.status != "running":
            return job

        task = self._job_tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        job = await self._jobs.get(job_id)
        if job is None:
            return None
        if job.status != "running":
            return job

        final_text = await self._append_cancelled_message(job.session_name)
        return await self._jobs.set_cancelled(
            job_id,
            final_response=final_text,
            final_response_content=final_text,
        )

    async def cancel_jobs_for_session(self, session_name: str) -> list[ConversationJob]:
        running_jobs = await self._jobs.list_for_session(
            session_name,
            status="running",
        )
        if not running_jobs:
            return []

        tasks: list[asyncio.Task[None]] = []
        for job in running_jobs:
            task = self._job_tasks.get(job.job_id)
            if task is None or task.done():
                continue
            task.cancel()
            tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        cancelled_jobs: list[ConversationJob] = []
        for job in running_jobs:
            current_job = await self._jobs.get(job.job_id)
            if current_job is None or current_job.status != "running":
                if current_job is not None:
                    cancelled_jobs.append(current_job)
                continue
            updated_job = await self._jobs.set_cancelled(
                job.job_id,
                final_response="",
                final_response_content="",
            )
            if updated_job is not None:
                cancelled_jobs.append(updated_job)
        return cancelled_jobs

    async def mark_session_deleted(self, session_name: str) -> int:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            generation = self._session_deletion_generations.get(session_name, 0) + 1
            self._session_deletion_generations[session_name] = generation
            self._deleted_sessions.add(session_name)
        mark_deleted = getattr(self._agent_runner, "mark_session_deleted", None)
        if mark_deleted is not None:
            await mark_deleted(session_name)
        return generation

    async def restore_session(
        self,
        session_name: str,
        *,
        expected_deletion_generation: int | None = None,
    ) -> bool:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            current_generation = self._session_deletion_generations.get(
                session_name,
                0,
            )
            if (
                expected_deletion_generation is not None
                and current_generation != expected_deletion_generation
            ):
                return False
            self._deleted_sessions.discard(session_name)
        restore = getattr(self._agent_runner, "restore_session", None)
        if restore is not None:
            await restore(session_name)
        return True

    async def session_deletion_state(self, session_name: str) -> tuple[bool, int]:
        session_name = normalize_session_name(session_name)
        async with self._deleted_sessions_guard:
            return (
                session_name in self._deleted_sessions,
                self._session_deletion_generations.get(session_name, 0),
            )

    async def job_counts(self) -> dict[str, int]:
        for job in await self._jobs.list_jobs(limit=1000):
            await self._refresh_job_approval_state(job)
        return await self._jobs.counts()
