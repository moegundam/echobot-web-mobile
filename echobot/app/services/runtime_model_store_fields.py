"""State seeding, normalization, and secret helpers for runtime models."""
from __future__ import annotations

import os
import re
import stat
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .model_profiles import (
    DEFAULT_ACTIVE_PROFILE_ID,
    DEFAULT_PROFILE_IDS,
    MAX_LABEL_LENGTH,
    MAX_PROFILE_COUNT,
    MAX_PROFILE_ID_LENGTH,
    MAX_SECRET_LENGTH,
    MAX_VALUE_LENGTH,
    ModelProfileService,
    PROFILE_ID_PATTERN,
)
from .runtime_profile_projections import (
    live2d_item_to_legacy_profile,
    llm_item_to_legacy_profile,
    voice_item_to_legacy_profile,
)


def _seed_llm_state(model_profiles: ModelProfileService) -> dict[str, Any]:
    payload = model_profiles.list_profiles()
    items: dict[str, dict[str, Any]] = {}
    for profile in _legacy_profiles(payload):
        profile_id = str(profile.get("profile_id") or "")
        chat = _legacy_section(profile, "chat")
        items[profile_id] = {
            "id": profile_id,
            "name": str(profile.get("label") or profile_id),
            "provider": str(chat.get("provider") or "openai-compatible"),
            "model": str(chat.get("model") or ""),
            "base_url": str(chat.get("base_url") or ""),
            "temperature": chat.get("temperature"),
            "max_tokens": chat.get("max_tokens"),
            "updated_at": str(profile.get("updated_at") or ""),
        }
    return {
        "active_model_id": str(payload.get("active_profile_id") or DEFAULT_ACTIVE_PROFILE_ID),
        "models": items,
    }


def _seed_llm_secrets(model_profiles: ModelProfileService) -> dict[str, Any]:
    payload = model_profiles.list_profiles()
    secrets: dict[str, Any] = {"profiles": {}}
    for profile in _legacy_profiles(payload):
        profile_id = str(profile.get("profile_id") or "")
        chat = _legacy_section(profile, "chat")
        if str(chat.get("api_key_source") or "") != "profile":
            continue
        runtime_profile = model_profiles.get_profile_for_runtime(profile_id)
        api_key = _legacy_section(runtime_profile, "chat").get("api_key")
        if api_key:
            secrets["profiles"].setdefault(profile_id, {})["chat"] = {
                "api_key": _clean_secret(api_key),
            }
    return secrets


def _seed_voice_state(model_profiles: ModelProfileService) -> dict[str, Any]:
    payload = model_profiles.list_profiles()
    items: dict[str, dict[str, Any]] = {}
    for profile in _legacy_profiles(payload):
        profile_id = str(profile.get("profile_id") or "")
        items[profile_id] = {
            "id": profile_id,
            "name": str(profile.get("label") or profile_id),
            "tts": _speech_seed_section(_legacy_section(profile, "tts")),
            "asr": _speech_seed_section(_legacy_section(profile, "asr")),
            "updated_at": str(profile.get("updated_at") or ""),
        }
    return {
        "active_voice_profile_id": str(payload.get("active_profile_id") or DEFAULT_ACTIVE_PROFILE_ID),
        "profiles": items,
    }


def _seed_voice_secrets(model_profiles: ModelProfileService) -> dict[str, Any]:
    payload = model_profiles.list_profiles()
    secrets: dict[str, Any] = {"profiles": {}}
    for profile in _legacy_profiles(payload):
        profile_id = str(profile.get("profile_id") or "")
        runtime_profile = model_profiles.get_profile_for_runtime(profile_id)
        for section in ("tts", "asr"):
            public_section = _legacy_section(profile, section)
            if str(public_section.get("api_key_source") or "") != "profile":
                continue
            api_key = _legacy_section(runtime_profile, section).get("api_key")
            if api_key:
                secrets["profiles"].setdefault(profile_id, {})[section] = {
                    "api_key": _clean_secret(api_key),
                }
    return secrets


def _seed_live2d_state(model_profiles: ModelProfileService) -> dict[str, Any]:
    payload = model_profiles.list_profiles()
    items: dict[str, dict[str, Any]] = {}
    for profile in _legacy_profiles(payload):
        profile_id = str(profile.get("profile_id") or "")
        live2d = _legacy_section(profile, "live2d")
        items[profile_id] = {
            "id": profile_id,
            "name": str(profile.get("label") or profile_id),
            "selection_key": str(live2d.get("selection_key") or ""),
            "updated_at": str(profile.get("updated_at") or ""),
        }
    return {
        "active_live2d_model_id": str(payload.get("active_profile_id") or DEFAULT_ACTIVE_PROFILE_ID),
        "models": items,
    }


def _default_llm_item(item_id: str) -> dict[str, Any]:
    name = f"Profile {item_id.upper()}" if item_id else "New LLM Model"
    return {
        "id": item_id,
        "name": name,
        "provider": _env_text("LLM_PROVIDER", "openai-compatible"),
        "model": _env_text("LLM_MODEL"),
        "base_url": _env_text("LLM_BASE_URL"),
        "temperature": None,
        "max_tokens": None,
        "updated_at": "",
    }


def _default_voice_item(item_id: str) -> dict[str, Any]:
    name = f"Profile {item_id.upper()}" if item_id else "New Voice Profile"
    return {
        "id": item_id,
        "name": name,
        "tts": {
            "provider": _env_text("ECHOBOT_TTS_PROVIDER"),
            "model": _env_text("ECHOBOT_TTS_OPENAI_MODEL"),
            "base_url": _env_text("ECHOBOT_TTS_OPENAI_BASE_URL"),
            "voice": _env_text("ECHOBOT_TTS_OPENAI_DEFAULT_VOICE"),
        },
        "asr": {
            "provider": _env_text("ECHOBOT_ASR_PROVIDER"),
            "model": _env_text("ECHOBOT_ASR_OPENAI_MODEL"),
            "base_url": _env_text("ECHOBOT_ASR_OPENAI_BASE_URL"),
            "language": _env_text("ECHOBOT_ASR_OPENAI_LANGUAGE"),
        },
        "updated_at": "",
    }


def _default_live2d_item(item_id: str) -> dict[str, Any]:
    name = f"Profile {item_id.upper()}" if item_id else "New Live2D Model"
    return {
        "id": item_id,
        "name": name,
        "selection_key": _env_text("ECHOBOT_WEB_LIVE2D_MODEL"),
        "updated_at": "",
    }


def _speech_seed_section(section: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": str(section.get("provider") or ""),
        "model": str(section.get("model") or ""),
        "base_url": str(section.get("base_url") or ""),
        "voice": str(section.get("voice") or ""),
        "language": str(section.get("language") or ""),
    }


def _merge_item(default_item: dict[str, Any], raw_item: dict[str, Any]) -> dict[str, Any]:
    item = deepcopy(default_item)
    updates = _normalize_item_updates(raw_item, ())
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(item.get(key), dict):
            item[key].update(value)
        else:
            item[key] = value
    item["id"] = default_item["id"]
    item["updated_at"] = _clean_text(raw_item.get("updated_at", ""), MAX_VALUE_LENGTH)
    return item


def _normalize_item_updates(
    updates: dict[str, Any],
    secret_sections: tuple[str, ...],
) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    secret_updates: dict[str, Any] = {}
    if "name" in updates and updates["name"] is not None:
        normalized["name"] = _clean_label(updates["name"])
    for key in ("provider", "model", "base_url", "selection_key"):
        if key in updates:
            normalized[key] = _clean_text(updates[key], MAX_VALUE_LENGTH)
    if "temperature" in updates:
        value = updates["temperature"]
        normalized["temperature"] = None if value is None else float(value)
    if "max_tokens" in updates:
        value = updates["max_tokens"]
        normalized["max_tokens"] = None if value is None else int(value)
    for section in ("tts", "asr"):
        if section not in updates or updates[section] is None:
            continue
        raw_section = updates[section]
        if not isinstance(raw_section, dict):
            raise ValueError(f"Model profile {section} settings must be an object")
        normalized[section] = {}
        for key in ("provider", "model", "base_url", "voice", "language"):
            if key in raw_section:
                normalized[section][key] = _clean_text(raw_section[key], MAX_VALUE_LENGTH)
        section_secret_updates = _secret_updates_from_section(raw_section)
        if section in secret_sections and section_secret_updates:
            secret_updates[section] = section_secret_updates
    if "api_key" in updates or "clear_api_key" in updates:
        chat_secret_updates = _secret_updates_from_section(updates)
        if "chat" in secret_sections and chat_secret_updates:
            secret_updates["chat"] = chat_secret_updates
    if secret_updates:
        normalized["secrets"] = secret_updates
    return normalized


def _secret_updates_from_section(section: dict[str, Any]) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if bool(section.get("clear_api_key", False)):
        updates["clear_api_key"] = True
    if "api_key" in section:
        api_key = _clean_secret(section.get("api_key", ""))
        if api_key:
            updates["api_key"] = api_key
    return updates


def _apply_secret_updates(
    secrets: dict[str, Any],
    item_id: str,
    updates: dict[str, Any],
) -> None:
    profiles = secrets.setdefault("profiles", {})
    profile_secrets = profiles.setdefault(item_id, {})
    for section, section_updates in updates.items():
        if section_updates.get("clear_api_key"):
            raw_section = profile_secrets.get(section)
            if isinstance(raw_section, dict):
                raw_section.pop("api_key", None)
            if not raw_section:
                profile_secrets.pop(section, None)
        api_key = section_updates.get("api_key")
        if api_key:
            profile_secrets.setdefault(section, {})["api_key"] = api_key
    if not profile_secrets:
        profiles.pop(item_id, None)


def _strip_secret_section(
    item: dict[str, Any],
    secrets: dict[str, Any],
    item_id: str,
    section: str,
    env_name: str,
) -> None:
    target = item if section == "chat" else item.get(section, {})
    if not isinstance(target, dict):
        return
    target.pop("api_key", None)
    configured, source = _secret_status(secrets, item_id, section, env_name)
    target["api_key_configured"] = configured
    target["api_key_source"] = source


def _inject_effective_secrets(
    item: dict[str, Any],
    secrets: dict[str, Any],
    item_id: str,
    sections: tuple[str, ...],
    env_names: dict[str, str],
) -> None:
    for section in sections:
        api_key = _effective_secret(secrets, item_id, section, env_names.get(section, ""))
        if not api_key:
            continue
        target = item if section == "chat" else item.setdefault(section, {})
        if isinstance(target, dict):
            target["api_key"] = api_key


def _effective_secret(
    secrets: dict[str, Any],
    item_id: str,
    section: str,
    env_name: str,
) -> str:
    profile_secret = _profile_secret(secrets, item_id, section)
    if profile_secret:
        return profile_secret
    return os.environ.get(env_name, "").strip() if env_name else ""


def _secret_status(
    secrets: dict[str, Any],
    item_id: str,
    section: str,
    env_name: str,
) -> tuple[bool, str]:
    if _profile_secret(secrets, item_id, section):
        return True, "profile"
    env_secret = os.environ.get(env_name, "").strip() if env_name else ""
    if _is_configured_secret(env_secret):
        return True, "environment"
    return False, ""


def _profile_secret(secrets: dict[str, Any], item_id: str, section: str) -> str:
    raw_profile = secrets.get("profiles", {}).get(item_id, {})
    if not isinstance(raw_profile, dict):
        return ""
    raw_section = raw_profile.get(section, {})
    if not isinstance(raw_section, dict):
        return ""
    return _clean_secret(raw_section.get("api_key", ""))


def _coerce_active_id(value: Any, items: dict[str, Any]) -> str:
    try:
        normalized_id = _normalize_id(str(value))
    except ValueError:
        normalized_id = DEFAULT_ACTIVE_PROFILE_ID
    if normalized_id in items:
        return normalized_id
    if DEFAULT_ACTIVE_PROFILE_ID in items:
        return DEFAULT_ACTIVE_PROFILE_ID
    return next(iter(items), DEFAULT_ACTIVE_PROFILE_ID)


def _legacy_profiles(payload: dict[str, Any]) -> list[dict[str, Any]]:
    profiles = payload.get("profiles")
    if not isinstance(profiles, list):
        return []
    return [profile for profile in profiles if isinstance(profile, dict)]


def _legacy_section(profile: dict[str, Any], section_name: str) -> dict[str, Any]:
    section = profile.get(section_name)
    return section if isinstance(section, dict) else {}


def _normalize_id(item_id: str) -> str:
    normalized_id = str(item_id or "").strip().lower()
    if not PROFILE_ID_PATTERN.fullmatch(normalized_id):
        raise ValueError(f"Invalid model profile id: {item_id}")
    return normalized_id


def _next_id(label: str, items: dict[str, Any]) -> str:
    base = _slug_from_label(label) or "profile"
    candidate = base
    suffix = 2
    while candidate in items:
        suffix_text = f"-{suffix}"
        candidate = f"{base[:MAX_PROFILE_ID_LENGTH - len(suffix_text)]}{suffix_text}"
        suffix += 1
    return candidate


def _slug_from_label(label: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", label.strip().lower())
    normalized = normalized.strip("-")
    if not normalized:
        return "profile"
    return normalized[:MAX_PROFILE_ID_LENGTH].rstrip("-") or "profile"


def _clean_label(value: Any) -> str:
    label = _clean_text(value, MAX_LABEL_LENGTH)
    if not label:
        raise ValueError("Model profile label cannot be empty")
    return label


def _clean_text(value: Any, max_length: int) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > max_length:
        raise ValueError("Model profile value is too long")
    return cleaned


def _clean_secret(value: Any) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > MAX_SECRET_LENGTH:
        raise ValueError("Model profile secret is too long")
    return cleaned


def _is_configured_secret(value: str) -> bool:
    cleaned = value.strip()
    return bool(cleaned and cleaned.upper() != "EMPTY")


def _env_text(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _snapshot_file(path: Path) -> tuple[bytes, int] | None:
    try:
        file_stat = path.stat()
        return path.read_bytes(), stat.S_IMODE(file_stat.st_mode)
    except FileNotFoundError:
        return None


def _fsync_directory(path: Path) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
