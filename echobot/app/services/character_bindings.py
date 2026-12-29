"""Runtime binding checks and updates shared by character mutations."""

from __future__ import annotations

import asyncio
from typing import Any

from .runtime_profile_composer import (
    SPLIT_RUNTIME_PROFILE_FIELDS,
    apply_runtime_profile_for_role,
)


class CharacterBindings:
    """Binding operations use the owning application service's runtime and lock."""

    _runtime: Any

    async def _set_or_clear_binding(
        self,
        role_name: str,
        model_profile_id: str | None,
    ) -> dict[str, Any]:
        normalized_profile_id = str(model_profile_id or "").strip()
        if not normalized_profile_id:
            return await self._clear_model_profile_binding(role_name)

        payload = await self._set_model_profile_binding(
            role_name,
            normalized_profile_id,
        )
        return await self._activate_binding_for_current_role(
            role_name,
            normalized_profile_id,
            payload,
        )

    async def _existing_model_profile_id(self, profile_id: str) -> str:
        normalized_id = str(profile_id or "").strip()
        if not normalized_id:
            return ""
        for service_name in (
            "llm_model_service",
            "voice_model_service",
            "live2d_model_service",
        ):
            service = getattr(self._runtime, service_name, None)
            getter = getattr(service, "get_runtime_profile", None)
            if getter is None:
                continue
            try:
                await asyncio.to_thread(getter, normalized_id)
                return normalized_id
            except ValueError:
                continue
        try:
            await asyncio.to_thread(
                self._runtime.model_profile_service.get_profile,
                normalized_id,
            )
        except ValueError:
            return ""
        return normalized_id

    async def _runtime_bindings_for_role(self, role_name: str) -> dict[str, str]:
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.runtime_bindings_for_role,
            role_name,
        )

    async def _set_runtime_bindings_from_payload(
        self,
        role_name: str,
        payload: dict[str, Any],
    ) -> dict[str, str]:
        updates: dict[str, str] = {}
        for field_name in (
            "llm_model_id",
            "voice_profile_id",
            "live2d_model_id",
            "default_channel_type",
            "default_channel_integration_id",
        ):
            if field_name not in payload:
                continue
            updates[field_name] = str(payload.get(field_name) or "").strip()

        for field_name in SPLIT_RUNTIME_PROFILE_FIELDS:
            if updates.get(field_name):
                await self._require_profile_for_field(
                    field_name,
                    updates[field_name],
                )

        if not updates:
            return await self._runtime_bindings_for_role(role_name)
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_runtime_bindings,
            role_name,
            updates,
        )

    async def _migrate_character_settings(
        self,
        *,
        old_role_name: str,
        new_role_name: str,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> None:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_emotion_maps,
            new_role_name,
            emotion_maps,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_runtime_bindings,
            new_role_name,
            runtime_bindings,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_role,
            old_role_name,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_model_profile_binding,
            old_role_name,
        )
        await asyncio.to_thread(
            self._runtime.model_profile_service.clear_role_binding,
            old_role_name,
        )
        if model_profile_id:
            await self._set_or_clear_binding(
                new_role_name,
                model_profile_id,
            )

    async def _validate_runtime_bindings_payload(
        self,
        payload: dict[str, Any],
    ) -> None:
        if (
            not payload.get("clear_model_profile_binding")
            and "model_profile_id" in payload
        ):
            profile_id = str(payload.get("model_profile_id") or "").strip()
            if profile_id:
                await asyncio.to_thread(
                    self._runtime.model_profile_service.get_profile,
                    profile_id,
                )

        for field_name in SPLIT_RUNTIME_PROFILE_FIELDS:
            if field_name not in payload:
                continue
            profile_id = str(payload.get(field_name) or "").strip()
            if profile_id:
                await self._require_profile_for_field(field_name, profile_id)

    async def _require_profile_for_field(
        self,
        field_name: str,
        profile_id: str,
    ) -> None:
        normalized_id = str(profile_id or "").strip()
        service_names = {
            "llm_model_id": "llm_model_service",
            "voice_profile_id": "voice_model_service",
            "live2d_model_id": "live2d_model_service",
        }
        service_name = service_names.get(field_name)
        if service_name is None:
            raise ValueError(f"Unsupported Character binding field: {field_name}")
        service = getattr(self._runtime, service_name, None)
        getter = getattr(service, "get_runtime_profile", None)
        if getter is not None:
            await asyncio.to_thread(getter, normalized_id)
            return
        await asyncio.to_thread(
            self._runtime.model_profile_service.get_profile,
            normalized_id,
        )

    async def _activate_binding_for_current_role(
        self,
        role_name: str,
        profile_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if self._runtime.session_service is None or self._runtime.context is None:
            return payload

        current_session = await self._runtime.session_service.load_current_session()
        current_role_name = await self._runtime.context.coordinator.current_role_name(
            current_session.name,
        )
        if current_role_name != role_name:
            return payload

        applied_payload = await apply_runtime_profile_for_role(
            self._runtime,
            role_name,
            preferred_profile_id=profile_id,
        )
        if profile_id and getattr(self._runtime, "llm_model_service", None) is not None:
            await asyncio.to_thread(
                self._runtime.llm_model_service.activate_model,
                profile_id,
            )
        return applied_payload or payload

    async def _emotion_maps_for_role(self, role_name: str) -> list[dict[str, str]]:
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.emotion_maps_for_role,
            role_name,
        )

    async def _set_model_profile_binding(
        self,
        role_name: str,
        profile_id: str,
    ) -> dict[str, Any]:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_model_profile_binding,
            role_name,
            profile_id,
        )
        return await asyncio.to_thread(
            self._runtime.model_profile_service.set_role_binding,
            role_name,
            profile_id,
        )

    async def _clear_model_profile_binding(
        self,
        role_name: str,
    ) -> dict[str, Any]:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_model_profile_binding,
            role_name,
        )
        return await asyncio.to_thread(
            self._runtime.model_profile_service.clear_role_binding,
            role_name,
        )
