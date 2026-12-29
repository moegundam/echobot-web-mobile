"""Privacy-preserving, owner-runtime-only admin search projection."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable

from .model_profile_compat import model_profiles_payload


PER_TYPE_LIMIT = 8


async def admin_search(runtime, query: str) -> dict[str, object]:
    """Search only safe labels from the already-authorized runtime.

    The projection deliberately omits session summaries, prompts, provider URLs,
    and every credential field.  It performs no provider operation.
    """

    needle = str(query or "").strip().casefold()
    if not needle:
        return {"items": [], "partial": False}

    sessions_task = asyncio.create_task(_session_items(runtime, needle))
    characters_task = asyncio.create_task(_character_items(runtime, needle))
    profiles_task = asyncio.create_task(_model_items(runtime, needle))
    session_result, character_result, model_result = await asyncio.gather(
        sessions_task,
        characters_task,
        profiles_task,
    )
    results = (session_result, character_result, model_result)
    return {
        "items": [item for items, _partial in results for item in items],
        "partial": any(partial for _items, partial in results),
    }


async def _session_items(runtime, needle: str) -> tuple[list[dict[str, str]], bool]:
    rows = await runtime.session_service.list_sessions()
    return _named_matches(rows, "session", needle)


async def _character_items(runtime, needle: str) -> tuple[list[dict[str, str]], bool]:
    registry = getattr(getattr(runtime, "context", None), "role_registry", None)
    if registry is None:
        return [], False
    cards = await asyncio.to_thread(registry.cards)
    return _named_matches(cards, "character", needle)


def _named_matches(rows: Iterable[object], kind: str, needle: str) -> tuple[list[dict[str, str]], bool]:
    matches = []
    for row in rows:
        name = str(getattr(row, "name", "")).strip()
        if needle not in name.casefold():
            continue
        if len(matches) == PER_TYPE_LIMIT:
            return matches, True
        matches.append(_item(kind, name, name))
    return matches, False


async def _model_items(runtime, needle: str) -> tuple[list[dict[str, str]], bool]:
    payload = await model_profiles_payload(runtime)
    profiles = payload.get("profiles", []) if isinstance(payload, dict) else []
    candidates: list[dict[str, str]] = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        profile_id = str(profile.get("profile_id") or "").strip()
        label = str(profile.get("label") or "").strip()
        chat = profile.get("chat")
        chat_model = str(chat.get("model") or "").strip() if isinstance(chat, dict) else ""
        if not profile_id or not _matches(needle, profile_id, label, chat_model):
            continue
        if len(candidates) == PER_TYPE_LIMIT:
            return candidates, True
        candidates.append(_item("model", profile_id, label or chat_model or profile_id))
    return candidates, False


def _matches(needle: str, *values: str) -> bool:
    return any(needle in value.casefold() for value in values if value)


def _item(item_type: str, item_id: str, name: str) -> dict[str, str]:
    return {"type": item_type, "id": item_id, "name": name}
