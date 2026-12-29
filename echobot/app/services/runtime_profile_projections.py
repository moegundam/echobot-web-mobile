"""Map domain records to legacy runtime profiles after the repository selects their fields.

The repository decides whether credentials are available. The combined public
catalog also applies its own field allowlist in model_profile_compat.
"""
from __future__ import annotations

from typing import Any


def llm_item_to_legacy_profile(item: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(item.get("id") or "")
    return {
        "profile_id": profile_id,
        "label": str(item.get("name") or profile_id),
        "chat": _llm_item_to_chat(item),
        "tts": {},
        "asr": {},
        "live2d": {},
        "updated_at": str(item.get("updated_at") or ""),
    }


def voice_item_to_legacy_profile(item: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(item.get("id") or "")
    sections = _voice_item_to_sections(item)
    return {
        "profile_id": profile_id,
        "label": str(item.get("name") or profile_id),
        "chat": {},
        "tts": sections["tts"],
        "asr": sections["asr"],
        "live2d": {},
        "updated_at": str(item.get("updated_at") or ""),
    }


def live2d_item_to_legacy_profile(item: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(item.get("id") or "")
    return {
        "profile_id": profile_id,
        "label": str(item.get("name") or profile_id),
        "chat": {},
        "tts": {},
        "asr": {},
        "live2d": _live2d_item_to_section(item),
        "updated_at": str(item.get("updated_at") or ""),
    }


def _llm_item_to_chat(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider": str(item.get("provider") or "openai-compatible"),
        "model": str(item.get("model") or ""),
        "base_url": str(item.get("base_url") or ""),
        "temperature": item.get("temperature"),
        "max_tokens": item.get("max_tokens"),
        **({"api_key": item["api_key"]} if item.get("api_key") else {}),
        **({"api_key_configured": item["api_key_configured"]} if "api_key_configured" in item else {}),
        **({"api_key_source": item["api_key_source"]} if "api_key_source" in item else {}),
    }


def _voice_item_to_sections(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "tts": _speech_section(item.get("tts")),
        "asr": _speech_section(item.get("asr")),
    }


def _speech_section(value: Any) -> dict[str, Any]:
    section = value if isinstance(value, dict) else {}
    return {
        "provider": str(section.get("provider") or ""),
        "model": str(section.get("model") or ""),
        "base_url": str(section.get("base_url") or ""),
        "voice": str(section.get("voice") or ""),
        "language": str(section.get("language") or ""),
        **({"api_key": section["api_key"]} if section.get("api_key") else {}),
        **({"api_key_configured": section["api_key_configured"]} if "api_key_configured" in section else {}),
        **({"api_key_source": section["api_key_source"]} if "api_key_source" in section else {}),
    }


def _live2d_item_to_section(item: dict[str, Any]) -> dict[str, Any]:
    return {"selection_key": str(item.get("selection_key") or "")}
