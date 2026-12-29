from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Response

from ..auth import AccessRole
from ..services.access_projection import project_health_payload
from ..services.admin_overview import admin_overview
from ..services.admin_search import admin_search
from ..state import get_admin_runtime, get_app_runtime, get_request_access_role


router = APIRouter(tags=["health"])


@router.get("/health")
async def get_health(
    runtime=Depends(get_app_runtime),
    access_role: AccessRole = Depends(get_request_access_role),
) -> dict[str, object]:
    payload = await runtime.health_snapshot()
    return project_health_payload(payload, access_role)


@router.get("/admin/overview")
async def overview(response: Response, runtime=Depends(get_admin_runtime)) -> dict[str, object]:
    response.headers["Cache-Control"] = "private, no-store"
    return await admin_overview(runtime)


@router.get("/admin/search")
async def search_admin_runtime(
    response: Response,
    q: str = Query(default="", max_length=100),
    runtime=Depends(get_admin_runtime),
) -> dict[str, object]:
    response.headers["Cache-Control"] = "private, no-store"
    return await admin_search(runtime, q)
