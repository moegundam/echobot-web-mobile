from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from ...channels import InboundMessage, get_channel_definition
from ...channels.types import ChannelAddress
from ...gateway import trusted_shared_session_metadata
from ...runtime.sessions import normalize_session_name
from ..services.channel_config import channel_config_payload
from ..services.channel_owner_scope import channel_owner_scope
from ..services.channels import ChannelActivationError
from ..services.runtime_context_events import notify_runtime_tree_contexts_changed
from ..state import get_app_runtime, require_admin_user


router = APIRouter(tags=["channels"])


class DiscordWebhookMessageRequest(BaseModel):
    channel_id: str = Field(..., max_length=128)
    user_id: str = Field(..., max_length=128)
    text: str = Field(..., max_length=8192)
    thread_id: str | None = Field(default=None, max_length=128)
    username: str = Field(default="", max_length=128)
    session_name: str | None = Field(default=None, max_length=128)

    @field_validator("user_id")
    @classmethod
    def require_user_id(cls, user_id: str) -> str:
        normalized_user_id = user_id.strip()
        if not normalized_user_id:
            raise ValueError("user_id is required")
        return normalized_user_id


class LocalChannelTestMessageRequest(BaseModel):
    chat_id: str = Field(default="local-test", max_length=128)
    sender_id: str = Field(default="local-user", max_length=128)
    text: str = Field(default="ping", max_length=8192)
    thread_id: str | None = Field(default=None, max_length=128)
    user_id: str | None = Field(default=None, max_length=128)
    session_name: str | None = Field(default=None, max_length=128)


@router.get("/channels/definitions")
async def get_channel_definitions(
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> list[dict[str, Any]]:
    scope = _channel_owner_scope_or_503(runtime)
    return scope.service.get_definitions()


@router.get("/channels/config")
async def get_channel_config(
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> dict[str, Any]:
    scope = _channel_owner_scope_or_503(runtime)
    config = await scope.service.get_config()
    return channel_config_payload(config)


@router.put("/channels/config")
async def update_channel_config(
    raw_config: dict[str, Any],
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> dict[str, Any]:
    scope = _channel_owner_scope_or_503(runtime)
    try:
        updated = await scope.service.update_config(raw_config)
    except TypeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ChannelActivationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    await notify_runtime_tree_contexts_changed(
        runtime,
        reason="channel_config_updated",
    )
    return channel_config_payload(updated)


@router.get("/channels/status")
async def get_channel_status(
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> dict[str, dict[str, bool]]:
    scope = _channel_owner_scope_or_503(runtime)
    return await scope.service.get_status()


@router.get("/channels/stage-targets")
async def get_channel_stage_targets(runtime=Depends(get_app_runtime)) -> dict[str, Any]:
    scope = _channel_owner_scope_or_503(runtime)
    return await scope.service.get_stage_targets()


@router.post("/channels/{channel_name}/smoke")
async def smoke_channel(
    channel_name: str,
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> dict[str, Any]:
    scope = _channel_owner_scope_or_503(runtime)
    try:
        return await scope.service.smoke_channel(channel_name)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Unknown channel") from exc


@router.post("/channels/{channel_name}/local-test-message")
async def publish_local_channel_test_message(
    channel_name: str,
    request: LocalChannelTestMessageRequest,
    runtime=Depends(get_app_runtime),
    _admin_user: str = Depends(require_admin_user),
) -> dict[str, Any]:
    normalized_channel_name = str(channel_name or "").strip().lower()
    if get_channel_definition(normalized_channel_name) is None:
        raise HTTPException(status_code=404, detail="Unknown channel")
    scope = _channel_owner_scope_or_503(runtime)
    if scope.bus is None:
        raise HTTPException(status_code=503, detail="Channel gateway is not ready")

    config = await scope.service.get_config()
    channel_config = config.get(normalized_channel_name, {}) if isinstance(config, dict) else {}
    if not isinstance(channel_config, dict):
        channel_config = {}
    allow_from = [str(item) for item in channel_config.get("allow_from", []) or []]
    if allow_from and "*" not in allow_from and request.sender_id not in allow_from:
        raise HTTPException(status_code=403, detail="Local test sender is not allowed")

    session_name = ""
    if request.session_name:
        try:
            session_name = normalize_session_name(request.session_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    await scope.bus.publish_inbound(
        InboundMessage(
            address=ChannelAddress(
                channel=normalized_channel_name,
                chat_id=request.chat_id,
                thread_id=request.thread_id,
                user_id=request.user_id,
            ),
            sender_id=request.sender_id,
            text=request.text,
            metadata=trusted_shared_session_metadata(
                session_name,
                metadata={"local_test": True},
            ),
        )
    )
    return {
        "accepted": True,
        "channel": normalized_channel_name,
        "session_name": session_name,
        "external_delivery": bool(
            scope.runtime.channel_status()
            .get(normalized_channel_name, {})
            .get("running", False)
        ),
    }


@router.post("/channels/discord/webhook")
async def receive_discord_webhook(
    request: DiscordWebhookMessageRequest,
    runtime=Depends(get_app_runtime),
    x_echobot_discord_secret: str = Header(default=""),
) -> dict[str, Any]:
    scope = _channel_owner_scope_or_503(runtime)
    if scope.bus is None:
        raise HTTPException(status_code=503, detail="Discord gateway is not ready")
    config = await scope.service.get_config()
    discord_config = config.get("discord", {}) if isinstance(config, dict) else {}
    if not isinstance(discord_config, dict):
        discord_config = {}
    configured_secret = str(discord_config.get("webhook_secret") or "").strip()
    if not configured_secret:
        raise HTTPException(
            status_code=503,
            detail="Discord webhook secret is not configured",
        )
    supplied_secret = str(x_echobot_discord_secret or "").strip()
    if not supplied_secret or not hmac.compare_digest(supplied_secret, configured_secret):
        raise HTTPException(status_code=401, detail="Discord webhook secret is invalid")
    if not bool(discord_config.get("enabled")):
        raise HTTPException(status_code=403, detail="Discord channel is disabled")
    allow_from = [str(item) for item in discord_config.get("allow_from", []) or []]
    if allow_from and "*" not in allow_from and request.user_id not in allow_from:
        raise HTTPException(status_code=403, detail="Discord sender is not allowed")

    session_name = ""
    if request.session_name:
        try:
            session_name = normalize_session_name(request.session_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    await scope.bus.publish_inbound(
        InboundMessage(
            address=ChannelAddress(
                channel="discord",
                chat_id=request.channel_id,
                thread_id=request.thread_id,
                user_id=None,
            ),
            sender_id=request.user_id,
            text=request.text,
            metadata=trusted_shared_session_metadata(
                session_name,
                metadata={
                    "username": request.username,
                    "discord_user_id": request.user_id,
                    "webhook": True,
                },
            ),
        )
    )
    return {
        "accepted": True,
        "channel": "discord",
        "session_name": session_name,
    }


def _channel_owner_scope_or_503(runtime):
    try:
        return channel_owner_scope(runtime)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
