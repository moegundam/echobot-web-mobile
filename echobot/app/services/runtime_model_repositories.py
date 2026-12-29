"""Public repositories for independently stored runtime-model domains."""
from __future__ import annotations

import os
from typing import Any

from .model_profiles import ModelProfileService
from .runtime_model_store import _DomainStore
from .runtime_model_store_fields import (
    _default_live2d_item,
    _default_llm_item,
    _default_voice_item,
    _seed_live2d_state,
    _seed_llm_secrets,
    _seed_llm_state,
    _seed_voice_secrets,
    _seed_voice_state,
)
from .runtime_profile_projections import (
    live2d_item_to_legacy_profile,
    llm_item_to_legacy_profile,
    voice_item_to_legacy_profile,
)


class LLMModelRepository:
    """Canonical LLM model repository seeded once from the legacy store."""

    def __init__(self, model_profiles: ModelProfileService) -> None:
        self._store = _DomainStore(
            path=model_profiles.storage_root / "llm_models.json",
            secret_path=model_profiles.storage_root / "llm_model_secrets.json",
            active_key="active_model_id",
            collection_key="models",
            default_item=_default_llm_item,
            project_legacy=llm_item_to_legacy_profile,
            seed_state=lambda: _seed_llm_state(model_profiles),
            seed_secrets=lambda: _seed_llm_secrets(model_profiles),
            secret_sections=("chat",),
            secret_env_names={"chat": "LLM_API_KEY"},
        )

    def list_payload(self) -> dict[str, Any]:
        return self._store.list_legacy_payload()

    def create(
        self,
        *,
        name: str,
        source_model_id: str | None = None,
    ) -> dict[str, Any]:
        item = self._store.create(name=name, source_id=source_model_id)
        return self._store.legacy_profile(item["id"])

    def update(self, model_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        item_updates: dict[str, Any] = {}
        if "name" in updates and updates["name"] is not None:
            item_updates["name"] = updates["name"]
        for key in (
            "provider",
            "model",
            "base_url",
            "temperature",
            "max_tokens",
            "api_key",
            "clear_api_key",
        ):
            if key in updates:
                item_updates[key] = updates[key]

        item = self._store.update(model_id, item_updates)
        return self._store.legacy_profile(item["id"])

    def activate(self, model_id: str) -> dict[str, Any]:
        self._store.activate(model_id)
        return self.list_payload()

    def delete(self, model_id: str) -> dict[str, Any]:
        self._store.delete(model_id)
        return self.list_payload()

    def get_runtime_profile(self, model_id: str) -> dict[str, Any]:
        return self._store.legacy_profile(model_id, include_secrets=True)

    def active_runtime_profile(self) -> dict[str, Any]:
        return self._store.active_legacy_profile(include_secrets=True)


class VoiceModelRepository:
    """Canonical voice profile repository seeded once from the legacy store."""

    def __init__(self, model_profiles: ModelProfileService) -> None:
        self._store = _DomainStore(
            path=model_profiles.storage_root / "voice_profiles.json",
            secret_path=model_profiles.storage_root / "voice_profile_secrets.json",
            active_key="active_voice_profile_id",
            collection_key="profiles",
            default_item=_default_voice_item,
            project_legacy=voice_item_to_legacy_profile,
            seed_state=lambda: _seed_voice_state(model_profiles),
            seed_secrets=lambda: _seed_voice_secrets(model_profiles),
            secret_sections=("tts", "asr"),
            secret_env_names={
                "tts": "ECHOBOT_TTS_OPENAI_API_KEY",
                "asr": "ECHOBOT_ASR_OPENAI_API_KEY",
            },
        )

    def list_payload(self) -> dict[str, Any]:
        return self._store.list_legacy_payload()

    def create(
        self,
        *,
        name: str,
        source_profile_id: str | None = None,
    ) -> dict[str, Any]:
        item = self._store.create(name=name, source_id=source_profile_id)
        return self._store.legacy_profile(item["id"])

    def update(self, profile_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        item_updates: dict[str, Any] = {}
        if "name" in updates and updates["name"] is not None:
            item_updates["name"] = updates["name"]
        if "tts" in updates and updates["tts"] is not None:
            item_updates["tts"] = dict(updates["tts"] or {})
        if "stt" in updates and updates["stt"] is not None:
            item_updates["asr"] = dict(updates["stt"] or {})

        item = self._store.update(profile_id, item_updates)
        return self._store.legacy_profile(item["id"])

    def activate(self, profile_id: str) -> dict[str, Any]:
        self._store.activate(profile_id)
        return self.list_payload()

    def delete(self, profile_id: str) -> dict[str, Any]:
        self._store.delete(profile_id)
        return self.list_payload()

    def get_runtime_profile(self, profile_id: str) -> dict[str, Any]:
        return self._store.legacy_profile(profile_id, include_secrets=True)

    def active_runtime_profile(self) -> dict[str, Any]:
        return self._store.active_legacy_profile(include_secrets=True)


class Live2DModelRepository:
    """Canonical Live2D repository seeded once from the legacy store."""

    def __init__(self, model_profiles: ModelProfileService) -> None:
        self._store = _DomainStore(
            path=model_profiles.storage_root / "live2d_models.json",
            secret_path=None,
            active_key="active_live2d_model_id",
            collection_key="models",
            default_item=_default_live2d_item,
            project_legacy=live2d_item_to_legacy_profile,
            seed_state=lambda: _seed_live2d_state(model_profiles),
            seed_secrets=lambda: {"profiles": {}},
            secret_sections=(),
            secret_env_names={},
        )

    def list_payload(self) -> dict[str, Any]:
        return self._store.list_legacy_payload()

    def create(
        self,
        *,
        name: str,
        source_model_id: str | None = None,
    ) -> dict[str, Any]:
        item = self._store.create(name=name, source_id=source_model_id)
        return self._store.legacy_profile(item["id"])

    def update(self, model_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        item_updates: dict[str, Any] = {}
        if "name" in updates and updates["name"] is not None:
            item_updates["name"] = updates["name"]
        if "selection_key" in updates:
            item_updates["selection_key"] = updates["selection_key"]

        item = self._store.update(model_id, item_updates)
        return self._store.legacy_profile(item["id"])

    def activate(self, model_id: str) -> dict[str, Any]:
        self._store.activate(model_id)
        return self.list_payload()

    def delete(self, model_id: str) -> dict[str, Any]:
        self._store.delete(model_id)
        return self.list_payload()

    def get_runtime_profile(self, model_id: str) -> dict[str, Any]:
        return self._store.legacy_profile(model_id, include_secrets=True)

    def active_runtime_profile(self) -> dict[str, Any]:
        return self._store.active_legacy_profile(include_secrets=True)
