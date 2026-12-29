from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from ...providers.local_models import local_queue, metrics_snapshot
from ..services.context_budget import context_budget
from ..state import get_admin_runtime, require_admin_user


router = APIRouter(prefix="/admin", tags=["inference-monitor"])


@router.get("/local-models/metrics")
async def get_inference_metrics(response: Response, _admin: str = Depends(require_admin_user)):
    response.headers["Cache-Control"] = "private, no-store"
    return {**metrics_snapshot(), "queue": local_queue.snapshot()}


@router.get("/context-budget")
async def get_context_budget(
    response: Response,
    session_name: str = Query(min_length=1, max_length=100),
    context_window: int = Query(8192, ge=256, le=262144),
    reserve: int = Query(1024, ge=0, le=65536),
    runtime=Depends(get_admin_runtime),
):
    response.headers["Cache-Control"] = "private, no-store"
    if reserve >= context_window:
        raise HTTPException(422, "Output reserve must be below the context window")
    try:
        return await context_budget(
            runtime, session_name, context_window=context_window, reserve=reserve,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, "Session or character not found") from exc
