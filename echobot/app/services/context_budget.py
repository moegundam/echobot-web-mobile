"""Read-only estimate of the selected session's saved text, not provider usage."""
from __future__ import annotations

import asyncio
from typing import Any

from ...memory.models import MemoryScopeContext
from .session_execution_policy import (
    SessionExecutionPolicyResolutionError,
    resolve_session_execution_policy,
)


def _estimate(text: str) -> int:
    # Byte-based heuristic keeps CJK text from being counted like ASCII.
    return (len(text.encode("utf-8")) + 3) // 4


def _history_estimate(session) -> int:
    return sum(_estimate(message.content_text) for message in session.history)


async def _memory_estimate(runtime, name: str) -> int | None:
    support = getattr(runtime.context, "memory_support", None)
    service = getattr(support, "service", None)
    if service is None:
        return None
    try:
        session, policy = await resolve_session_execution_policy(runtime, name)
        if policy.privacy_mode:
            return None
        context = MemoryScopeContext(owner_user_id=runtime.context.owner_user_id, session_name=session)
        facts = await asyncio.to_thread(service.inspect_context, context=context)
        # Limit the projection to accepted entries in this session's preview.
        selected = set(facts.get("context_entry_ids", ()))
        if "context_entry_ids" in facts:
            return sum(_estimate(row.content) for row in facts["entries"] if row.memory_id in selected)
        return (int(facts["context_characters"]) + 3) // 4
    except (SessionExecutionPolicyResolutionError, ValueError, PermissionError, KeyError):
        return None


async def context_budget(
    runtime, session_name: str, *, context_window: int = 8192, reserve: int = 1024,
) -> dict[str, Any]:
    if not 256 <= context_window <= 262144 or not 0 <= reserve < min(65537, context_window):
        raise ValueError("Invalid context window or reserve")
    session = await runtime.session_service.load_session(session_name)
    role = await runtime.role_service.get_role(session.metadata.get("role_name") or "default")
    history = await asyncio.to_thread(_history_estimate, session)
    compressed = _estimate(session.compressed_summary or "")
    prompt = _estimate(role.prompt or "")
    memory = await _memory_estimate(runtime, session_name)
    used = history + compressed + prompt + (memory or 0)
    balance = context_window - reserve - used
    return {
        "unit": "approximate_tokens", "context_window": context_window, "reserve": reserve,
        "history": history, "compressed_summary": compressed, "character_prompt": prompt,
        "memory": memory, "used": used, "available": max(balance, 0), "excess": max(-balance, 0),
    }
