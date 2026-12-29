from __future__ import annotations

import asyncio
import json
from contextlib import suppress

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from ...orchestration import SessionTurnConflictError
from ...turn_inputs import (
    has_file_processing_capability,
    resolve_attachment_files,
    resolve_attachment_images,
    resolve_file_attachment_route_mode,
)
from ..mappers import chat_job_response_from_job, chat_job_summary_from_job
from ..schemas import (
    ChatJobResponse,
    ChatJobsResponse,
    ChatJobTraceResponse,
    ChatRequest,
    ChatResponse,
)
from ..auth import AccessRole
from ..state import get_app_runtime, get_request_access_role, require_admin_user


router = APIRouter(tags=["chat"])


@router.post("/chat", response_model=ChatResponse)
async def run_chat(
    request: ChatRequest,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> ChatResponse:
    try:
        image_urls = await _resolve_chat_images(
            request,
            runtime.context.attachment_store,
            supports_image_input=runtime.context.supports_image_input,
        )
        file_attachments = await _resolve_chat_files(
            request,
            runtime.context.attachment_store,
            runtime.context.tool_workspace or runtime.context.workspace,
        )
        result = await runtime.chat_service.run_prompt(
            request.session_name,
            request.prompt,
            image_urls=image_urls,
            file_attachments=file_attachments,
            role_name=request.role_name,
            route_mode=await _resolve_effective_route_mode(
                request,
                runtime,
                has_file_attachments=bool(file_attachments),
                request_can_operate=access_role in {
                    AccessRole.ADMIN,
                    AccessRole.OPERATOR,
                },
            ),
            response_language=request.response_language,
            actor_user_id=runtime.context.owner_user_id,
            actor_role=access_role.value,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SessionTurnConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    return ChatResponse(
        session_name=result.session.name,
        response=result.response_text,
        response_content=result.response_content,
        updated_at=result.session.updated_at,
        steps=result.steps,
        compressed_summary=result.compressed_summary,
        delegated=result.delegated,
        completed=result.completed,
        job_id=result.job_id,
        status=result.status,
        role_name=result.role_name,
    )


@router.post("/chat/stream")
async def run_chat_stream(
    request: ChatRequest,
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> StreamingResponse:
    # Keep a slow client from buffering an entire generation in this process.
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=32)
    disconnected = asyncio.Event()

    async def on_chunk(chunk: str) -> None:
        await queue.put(
            _stream_payload_bytes(
                {
                    "type": "chunk",
                    "delta": chunk,
                }
            )
        )

    async def produce() -> None:
        try:
            image_urls = await _resolve_chat_images(
                request,
                runtime.context.attachment_store,
                supports_image_input=runtime.context.supports_image_input,
            )
            file_attachments = await _resolve_chat_files(
                request,
                runtime.context.attachment_store,
                runtime.context.tool_workspace or runtime.context.workspace,
            )
            result = await runtime.chat_service.run_prompt_stream(
                request.session_name,
                request.prompt,
                image_urls=image_urls,
                file_attachments=file_attachments,
                role_name=request.role_name,
                route_mode=await _resolve_effective_route_mode(
                    request,
                    runtime,
                    has_file_attachments=bool(file_attachments),
                    request_can_operate=access_role in {
                        AccessRole.ADMIN,
                        AccessRole.OPERATOR,
                    },
                ),
                on_chunk=on_chunk,
                response_language=request.response_language,
                actor_user_id=runtime.context.owner_user_id,
                actor_role=access_role.value,
            )
        except HTTPException as exc:
            await queue.put(
                _stream_payload_bytes(
                    {
                        "type": "error",
                        "message": str(exc.detail),
                        "status_code": exc.status_code,
                    }
                )
            )
        except ValueError as exc:
            await queue.put(
                _stream_payload_bytes(
                    {
                        "type": "error",
                        "message": str(exc),
                    }
                )
            )
        except SessionTurnConflictError as exc:
            await queue.put(
                _stream_payload_bytes(
                    {
                        "type": "error",
                        "message": str(exc),
                        "status_code": 409,
                    }
                )
            )
        except RuntimeError as exc:
            await queue.put(
                _stream_payload_bytes(
                    {
                        "type": "error",
                        "message": str(exc),
                    }
                )
            )
        else:
            await queue.put(
                _stream_payload_bytes(
                    {
                        "type": "done",
                        "session_name": result.session.name,
                        "response": result.response_text,
                        "response_content": result.response_content,
                        "updated_at": result.session.updated_at,
                        "steps": result.steps,
                        "compressed_summary": result.compressed_summary,
                        "delegated": result.delegated,
                        "completed": result.completed,
                        "job_id": result.job_id,
                        "status": result.status,
                        "role_name": result.role_name,
                    }
                )
            )
        finally:
            if not disconnected.is_set():
                await queue.put(None)

    async def body():
        producer_task = asyncio.create_task(produce())
        try:
            while True:
                payload = await queue.get()
                if payload is None:
                    break
                yield payload
        finally:
            disconnected.set()
            if not producer_task.done():
                producer_task.cancel()
            with suppress(asyncio.CancelledError):
                await producer_task

    return StreamingResponse(
        body(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/chat/jobs", response_model=ChatJobsResponse)
async def list_chat_jobs(
    session_name: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    runtime=Depends(get_app_runtime),
) -> ChatJobsResponse:
    jobs = await runtime.chat_service.list_jobs(
        session_name=session_name,
        status=status,
        limit=limit,
    )
    return ChatJobsResponse(
        jobs=[chat_job_summary_from_job(job) for job in jobs],
    )


@router.get("/chat/jobs/{job_id}", response_model=ChatJobResponse)
async def get_chat_job(
    job_id: str,
    runtime=Depends(get_app_runtime),
) -> ChatJobResponse:
    job = await runtime.chat_service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    return chat_job_response_from_job(job)


@router.get("/chat/jobs/{job_id}/trace", response_model=ChatJobTraceResponse)
async def get_chat_job_trace(
    job_id: str,
    runtime=Depends(get_app_runtime),
) -> ChatJobTraceResponse:
    job, events = await runtime.chat_service.get_job_trace(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    return ChatJobTraceResponse(
        job_id=job.job_id,
        session_name=job.session_name,
        status=job.status,
        updated_at=job.updated_at,
        events=events,
    )


@router.post("/chat/jobs/{job_id}/cancel", response_model=ChatJobResponse)
async def cancel_chat_job(
    job_id: str,
    runtime=Depends(get_app_runtime),
) -> ChatJobResponse:
    job = await runtime.chat_service.cancel_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job not found: {job_id}")

    return chat_job_response_from_job(job)


@router.post("/chat/jobs/{job_id}/retry", response_model=ChatResponse)
async def retry_chat_job(
    job_id: str,
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> ChatResponse:
    try:
        result = await runtime.chat_service.retry_job(job_id)
    except ValueError as exc:
        detail = str(exc)
        status_code = 404 if "不存在" in detail else 400
        raise HTTPException(status_code=status_code, detail=detail) from exc

    return ChatResponse(
        session_name=result.session.name,
        response=result.response_text,
        response_content=result.response_content,
        updated_at=result.session.updated_at,
        steps=result.steps,
        compressed_summary=result.compressed_summary,
        delegated=result.delegated,
        completed=result.completed,
        job_id=result.job_id,
        status=result.status,
        role_name=result.role_name,
    )


def _stream_payload_bytes(payload: dict[str, object]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")


async def _resolve_chat_images(
    request: ChatRequest,
    attachment_store,
    *,
    supports_image_input: bool,
) -> list[dict[str, str]]:
    if not supports_image_input or not request.images:
        return []
    return await asyncio.to_thread(
        resolve_attachment_images,
        attachment_store,
        request.images,
    )


async def _resolve_chat_files(
    request: ChatRequest,
    attachment_store,
    workspace,
) -> list[dict[str, object]]:
    if not request.files:
        return []
    return await asyncio.to_thread(
        resolve_attachment_files,
        attachment_store,
        workspace,
        request.files,
    )


async def _resolve_effective_route_mode(
    request: ChatRequest,
    runtime,
    *,
    has_file_attachments: bool,
    request_can_operate: bool,
):
    if not request_can_operate:
        if request.route_mode in {"auto", "force_agent"}:
            raise HTTPException(
                status_code=403,
                detail="Agent route mode requires operator access",
            )
        return "chat_only"

    can_process_files = False
    current_route_mode = None
    if has_file_attachments:
        can_process_files = has_file_processing_capability(
            runtime.context.skill_registry,
            getattr(runtime.context, "tool_registry_factory", None),
            request.session_name,
        )
    if request.route_mode is None and can_process_files:
        current_route_mode = await runtime.chat_service.current_route_mode(
            request.session_name,
        )

    return resolve_file_attachment_route_mode(
        requested_route_mode=request.route_mode,
        current_route_mode=current_route_mode,
        has_file_attachments=has_file_attachments,
        can_process_files=can_process_files,
    )
