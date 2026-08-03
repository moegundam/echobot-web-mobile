from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from ...mcp import MCPClientError, MCPProfileConflictError, MCPProfileValidationError
from ...tools import ToolPermission
from ..state import get_admin_runtime


router = APIRouter(tags=["mcp"])


class _StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MCPAllowedToolRequest(_StrictRequest):
    name: str = Field(..., min_length=1, max_length=128)
    risk: Literal["external", "system"]
    permissions: list[ToolPermission] = Field(default_factory=list, max_length=16)


class CreateMCPServerRequest(_StrictRequest):
    name: str = Field(..., min_length=1, max_length=128)
    transport: Literal["streamable_http", "stdio"]
    enabled: bool = False
    url: str = Field(default="", max_length=2048)
    command: str = Field(default="", max_length=1024)
    args: list[str] = Field(default_factory=list, max_length=32)
    cwd: str = Field(default="", max_length=1024)
    secret_ref: str = Field(default="", max_length=128)
    secret_env_name: str = Field(default="", max_length=128)
    timeout_seconds: float = Field(default=15.0, ge=1, le=120)
    max_output_bytes: int = Field(default=32 * 1024, ge=1024, le=256 * 1024)


class UpdateMCPServerRequest(_StrictRequest):
    expected_revision: int | None = Field(default=None, ge=1)
    name: str | None = Field(default=None, min_length=1, max_length=128)
    transport: Literal["streamable_http", "stdio"] | None = None
    enabled: bool | None = None
    url: str | None = Field(default=None, max_length=2048)
    command: str | None = Field(default=None, max_length=1024)
    args: list[str] | None = Field(default=None, max_length=32)
    cwd: str | None = Field(default=None, max_length=1024)
    secret_ref: str | None = Field(default=None, max_length=128)
    clear_secret_ref: bool | None = None
    secret_env_name: str | None = Field(default=None, max_length=128)
    timeout_seconds: float | None = Field(default=None, ge=1, le=120)
    max_output_bytes: int | None = Field(default=None, ge=1024, le=256 * 1024)
    allowed_tools: list[MCPAllowedToolRequest] | None = Field(
        default=None,
        max_length=100,
    )


@router.get("/mcp/servers")
async def list_mcp_servers(
    runtime=Depends(get_admin_runtime),
) -> list[dict[str, Any]]:
    return await _manager_or_503(runtime).list_profiles()


@router.post("/mcp/servers", status_code=201)
async def create_mcp_server(
    request: CreateMCPServerRequest,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    try:
        return await _manager_or_503(runtime).create_profile(
            request.model_dump(mode="json")
        )
    except MCPProfileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MCPProfileConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/mcp/servers/{profile_id}")
async def get_mcp_server(
    profile_id: str,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    try:
        return await _manager_or_503(runtime).get_profile(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None
    except MCPProfileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.patch("/mcp/servers/{profile_id}")
async def update_mcp_server(
    profile_id: str,
    request: UpdateMCPServerRequest,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    payload = request.model_dump(mode="json", exclude_unset=True)
    expected_revision = payload.pop("expected_revision", None)
    try:
        return await _manager_or_503(runtime).update_profile(
            profile_id,
            payload,
            expected_revision=expected_revision,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None
    except MCPProfileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MCPProfileConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.delete("/mcp/servers/{profile_id}", status_code=204)
async def delete_mcp_server(
    profile_id: str,
    expected_revision: int | None = Query(default=None, ge=1),
    runtime=Depends(get_admin_runtime),
) -> Response:
    try:
        await _manager_or_503(runtime).delete_profile(
            profile_id,
            expected_revision=expected_revision,
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None
    except MCPProfileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MCPProfileConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=204)


@router.post("/mcp/servers/{profile_id}/discover")
async def discover_mcp_server_tools(
    profile_id: str,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    try:
        return await _manager_or_503(runtime).discover(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None
    except MCPProfileConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MCPClientError as exc:
        raise HTTPException(
            status_code=_mcp_client_status(exc),
            detail={"code": exc.code, "message": "MCP discovery failed"},
        ) from exc


@router.post("/mcp/servers/{profile_id}/health")
async def check_mcp_server_health(
    profile_id: str,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    try:
        return await _manager_or_503(runtime).check_health(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None
    except MCPClientError as exc:
        raise HTTPException(
            status_code=_mcp_client_status(exc),
            detail={"code": exc.code, "message": "MCP health check failed"},
        ) from exc


@router.get("/mcp/servers/{profile_id}/health")
async def get_mcp_server_health(
    profile_id: str,
    runtime=Depends(get_admin_runtime),
) -> dict[str, Any]:
    try:
        return await _manager_or_503(runtime).health_snapshot(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="MCP server profile not found") from None


def _manager_or_503(runtime):
    context = getattr(runtime, "context", None)
    manager = getattr(context, "mcp_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="MCP runtime is not ready")
    return manager


def _mcp_client_status(exc: MCPClientError) -> int:
    if exc.code in {
        "maintenance_disabled",
        "http_url_rejected",
        "stdio_command_rejected",
        "stdio_cwd_rejected",
        "transport_not_supported",
    }:
        return 403
    return 502


__all__ = ["router"]
