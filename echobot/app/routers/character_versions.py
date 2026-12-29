from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict

from ..runtime import _context_storage_root
from ..services.character_profile_application import CharacterProfileApplicationService
from ..services.character_versions import CharacterVersionStore
from ..state import get_admin_runtime
from .character_profiles import _character_model_from_state


router = APIRouter(prefix="/character-profiles/{role_name}/versions", tags=["character-versions"])


class SaveSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _existing_role(role_name: str, response: Response, runtime=Depends(get_admin_runtime)):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        role = await runtime.role_service.get_role(role_name)
    except ValueError as exc:
        raise HTTPException(404, "Character not found") from exc
    if role.name != role_name:
        raise HTTPException(404, "Character not found")
    root = getattr(runtime, "storage_root", None) or _context_storage_root(runtime.context)
    return CharacterVersionStore(root), role.name


@router.get("")
async def list_versions(resource=Depends(_existing_role)):
    store, role = resource
    return {"versions": await asyncio.to_thread(store.list, role)}


@router.post("")
async def save_version(
    payload: SaveSnapshot,
    resource=Depends(_existing_role),
    runtime=Depends(get_admin_runtime),
):
    store, role = resource
    state = await CharacterProfileApplicationService(runtime).get(role)
    character = _character_model_from_state(state).model_dump(mode="json")
    return await asyncio.to_thread(store.snapshot, role, character)


@router.get("/{version_id}")
async def get_version(version_id: str, resource=Depends(_existing_role)):
    store, role = resource
    version = await asyncio.to_thread(store.get, role, version_id)
    if version is None:
        raise HTTPException(404, "Version not found")
    return version
