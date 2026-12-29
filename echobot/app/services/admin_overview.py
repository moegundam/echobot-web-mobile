"""Read-only dashboard projections for the authenticated administrator's runtime."""
import asyncio

from ..mappers import session_summary_model_from_info
from ...orchestration import role_name_from_metadata
from .model_profile_compat import model_profiles_payload


async def _memory_count(runtime):
    service = getattr(getattr(runtime.context, "memory_support", None), "service", None)
    if service is None:
        return None
    entries = await asyncio.to_thread(service.list_entries, review_status="pending", limit=500)
    return len(entries)


async def _tool_count(runtime):
    store = getattr(runtime.context, "approval_store", None)
    if store is None:
        return None
    return await store.pending_count(user_id=runtime.context.owner_user_id)


def _active_profile(data):
    if not isinstance(data, dict):
        return {}
    active = str(data.get("active_profile_id") or "")
    profiles = data.get("profiles")
    if not active or not isinstance(profiles, list):
        return {}
    return next(
        (
            profile for profile in profiles
            if isinstance(profile, dict) and str(profile.get("profile_id") or "") == active
        ),
        {},
    )


def _profile(data):
    profile = _active_profile(data)
    chat = profile.get("chat")
    tts = profile.get("tts")
    return {
        "model": str(chat.get("model") or "") if isinstance(chat, dict) else "",
        "voice": str(tts.get("voice") or "") if isinstance(tts, dict) else "",
    }


def _session_summary(row):
    return session_summary_model_from_info(row).model_dump(
        include={"name", "role_name", "updated_at", "message_count"},
    )


def _latest(rows, predicate):
    return max(
        (row for row in rows if predicate(row)),
        key=lambda row: row.updated_at,
        default=None,
    )


async def _has_character_selection(runtime, rows, profile_data) -> bool:
    if any(role_name_from_metadata(getattr(row, "metadata", {})) != "default" for row in rows):
        return True
    bindings = profile_data.get("role_bindings") if isinstance(profile_data, dict) else {}
    if isinstance(bindings, dict) and any(
        str(role).strip() not in {"", "default"} and str(profile_id).strip()
        for role, profile_id in bindings.items()
    ):
        return True
    registry = getattr(getattr(runtime, "context", None), "role_registry", None)
    if registry is not None:
        cards = await asyncio.to_thread(registry.cards)
        return any(str(getattr(card, "name", "")) not in {"", "default"} for card in cards)
    return False


async def _setup(runtime, rows, profile_data, model):
    resume = _latest(rows, lambda row: int(getattr(row, "message_count", 0)) > 0)
    if resume is not None:
        return {"step": "resume", "session": _session_summary(resume)}
    if not model.strip():
        return {"step": "model", "session": None}
    selected = _latest(rows, lambda row: str(getattr(row, "name", "")) != "default")
    if selected is not None:
        return {"step": "chat", "session": _session_summary(selected)}
    if await _has_character_selection(runtime, rows, profile_data):
        return {"step": "session", "session": None}
    return {"step": "character", "session": None}


def _recent(rows):
    # Deprioritize the empty bootstrap row on the dashboard only. Six
    # candidates suffice because session names are unique.
    recent, blank = [], []
    for row in rows[:6]:
        item = _session_summary(row)
        if item["name"] == "default" and not item["message_count"] and item["role_name"] == "default":
            blank.append(item)
        else:
            recent.append(item)
        if len(recent) == 5:
            break
    return (recent + blank)[:5]


def _review_state(value):
    if isinstance(value, BaseException):
        return "unavailable"
    return "disabled" if value is None else "ready"


async def admin_overview(runtime):
    tasks = {
        "sessions": runtime.session_service.list_sessions(),
        "pending_memory": _memory_count(runtime),
        "pending_tools": _tool_count(runtime),
        "profile_data": model_profiles_payload(runtime),
    }
    values = await asyncio.gather(*tasks.values(), return_exceptions=True)
    raw = dict(zip(tasks, values))
    results = {k: None if isinstance(v, BaseException) else v for k, v in raw.items()}
    rows, data = results["sessions"], results["profile_data"]
    recent = profile = setup = None
    if rows is not None:
        try:
            recent = _recent(rows)
        except Exception:
            pass
    if isinstance(data, dict):
        profile = _profile(data)
    if recent is not None and profile is not None:
        try:
            setup = await _setup(runtime, rows, data, profile["model"])
        except Exception:
            pass
    # Never expose the contents of requests, provider errors or memory entries.
    return {
        "recent": recent,
        "review_state": {
            kind: _review_state(raw["pending_" + kind]) for kind in ("memory", "tools")
        },
        "pending_memory": results["pending_memory"],
        "pending_tools": results["pending_tools"],
        "profile": profile,
        "setup": setup,
    }
