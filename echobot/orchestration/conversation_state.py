"""Pure and storage-adjacent state helpers used by the conversation coordinator.

Keeping these helpers outside ``ConversationCoordinator`` makes continuation
and visible-result receipt behavior independently testable without changing the
coordinator's existing call sites or patch points.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from ..models import (
    LLMMessage,
    MessageContent,
    TEXT_CONTENT_BLOCK_TYPE,
    message_content_blocks,
    normalize_message_content,
)
from ..runtime.sessions import ChatSession, normalize_session_name
from ..session_policy import SessionExecutionPolicy
from .jobs import ConversationJobStore
from .roleplay import ScheduledCronJobInfo


AGENT_HANDOFF_MAX_MESSAGES = 6
AGENT_HANDOFF_MAX_TOTAL_CHARS = 6000
AGENT_HANDOFF_MAX_MESSAGE_CHARS = 1800
PENDING_USER_INPUT_METADATA_KEY = "pending_user_input"
VISIBLE_FINALIZATIONS_METADATA_KEY = "visible_finalizations"
MAX_VISIBLE_FINALIZATION_MARKERS = 100


def try_parse_json_object(text: str) -> dict[str, object] | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def extract_scheduled_cron_job(
    messages: list[LLMMessage],
) -> ScheduledCronJobInfo | None:
    cron_add_calls: dict[str, str] = {}
    for message in messages:
        if message.role != "assistant":
            continue
        for tool_call in message.tool_calls:
            if tool_call.name != "cron":
                continue
            arguments = try_parse_json_object(tool_call.arguments)
            if not isinstance(arguments, dict):
                continue
            if str(arguments.get("action", "")).strip().lower() != "add":
                continue
            cron_add_calls[tool_call.id] = str(arguments.get("content", "")).strip()
    if not cron_add_calls:
        return None

    for message in messages:
        if message.role != "tool" or message.tool_call_id not in cron_add_calls:
            continue
        payload = try_parse_json_object(message.content)
        if not isinstance(payload, dict) or not payload.get("ok"):
            continue
        result = payload.get("result")
        if not isinstance(result, dict) or not result.get("created"):
            continue
        job = result.get("job")
        if not isinstance(job, dict):
            continue
        return ScheduledCronJobInfo(
            name=str(job.get("name", "")).strip(),
            schedule=str(job.get("schedule", "")).strip(),
            next_run_at=optional_text(job.get("next_run_at")),
            payload_kind=str(job.get("payload_kind", "")).strip(),
            payload_content=cron_add_calls.get(message.tool_call_id, ""),
        )
    return None


def build_visible_response_content(
    text: str = "",
    *,
    base_content: MessageContent = "",
    outbound_content_blocks: list[dict[str, Any]] | None = None,
) -> MessageContent:
    blocks: list[dict[str, Any]] = []
    cleaned_text = str(text or "").strip()
    if cleaned_text:
        blocks.append({"type": TEXT_CONTENT_BLOCK_TYPE, "text": cleaned_text})
    blocks.extend(message_content_blocks(base_content))
    blocks.extend(message_content_blocks(outbound_content_blocks or []))
    if not blocks:
        return ""
    if len(blocks) == 1 and blocks[0].get("type") == TEXT_CONTENT_BLOCK_TYPE:
        return str(blocks[0].get("text", ""))
    return blocks


def forced_agent_decision_for_pending_input() -> SimpleNamespace:
    return SimpleNamespace(
        requires_agent=True,
        route="agent",
        reason="Continue paused task after request_user_input",
    )


def json_sha256(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def message_content_sha256(content: MessageContent) -> str:
    return json_sha256(normalize_message_content(content))


def remember_visible_finalization(
    session: ChatSession,
    *,
    idempotency_key: str,
    message_index: int,
    source_result_sha256: str,
    role_name: str,
) -> None:
    if message_index >= 0:
        if message_index >= len(session.history):
            raise RuntimeError("Visible finalization message index is invalid")
        message = session.history[message_index]
        if message.role != "assistant":
            raise RuntimeError("Visible finalization message is not assistant output")
        message_sha256 = message_content_sha256(message.content)
    else:
        message_sha256 = message_content_sha256("")
    marker: dict[str, Any] = {
        "version": 1,
        "source_result_sha256": str(source_result_sha256),
        "message_index": int(message_index),
        "message_sha256": message_sha256,
        "role_name": str(role_name or ""),
    }
    marker["receipt_sha256"] = json_sha256(marker)
    metadata = dict(session.metadata)
    existing = metadata.get(VISIBLE_FINALIZATIONS_METADATA_KEY)
    markers = dict(existing) if isinstance(existing, dict) else {}
    markers[str(idempotency_key)] = marker
    while len(markers) > MAX_VISIBLE_FINALIZATION_MARKERS:
        markers.pop(next(iter(markers)))
    metadata[VISIBLE_FINALIZATIONS_METADATA_KEY] = markers
    session.metadata = metadata


def visible_finalization_marker(
    session: ChatSession,
    idempotency_key: str,
    *,
    source_result_sha256: str,
) -> dict[str, Any] | None:
    markers = session.metadata.get(VISIBLE_FINALIZATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    marker = markers.get(str(idempotency_key))
    if not isinstance(marker, dict):
        return None
    expected_fields = {
        "version", "source_result_sha256", "message_index", "message_sha256", "role_name", "receipt_sha256",
    }
    if set(marker) != expected_fields or marker.get("version") != 1:
        raise RuntimeError("Visible finalization receipt schema is invalid")
    if marker.get("source_result_sha256") != source_result_sha256:
        raise RuntimeError("Visible finalization source digest does not match")
    receipt = dict(marker)
    receipt_sha256 = str(receipt.pop("receipt_sha256", "")).strip()
    if receipt_sha256 != json_sha256(receipt):
        raise RuntimeError("Visible finalization receipt digest does not match")
    try:
        message_index = int(marker.get("message_index", -2))
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Visible finalization message index is invalid") from exc
    if message_index == -1:
        content: MessageContent = ""
    elif 0 <= message_index < len(session.history):
        message = session.history[message_index]
        if message.role != "assistant":
            raise RuntimeError("Visible finalization message role does not match")
        content = normalize_message_content(message.content)
    else:
        raise RuntimeError("Visible finalization message is unavailable")
    if message_content_sha256(content) != marker.get("message_sha256"):
        raise RuntimeError("Visible finalization message digest does not match")
    return {"content": content, "role_name": str(marker.get("role_name", "")).strip()}


def approval_visible_finalization_status(session: ChatSession, approval_id: str) -> str | None:
    markers = session.metadata.get(VISIBLE_FINALIZATIONS_METADATA_KEY)
    if not isinstance(markers, dict):
        return None
    for status in ("completed", "waiting_for_input", "waiting_for_approval"):
        idempotency_key = f"approval:{approval_id}:visible:{status}"
        marker = markers.get(idempotency_key)
        if not isinstance(marker, dict):
            continue
        source_result_sha256 = str(marker.get("source_result_sha256", "")).strip()
        visible_finalization_marker(
            session,
            idempotency_key,
            source_result_sha256=source_result_sha256,
        )
        return status
    return None


@dataclass(slots=True)
class _HandoffEntry:
    role: str
    content: str


def build_agent_handoff_text(*, session: ChatSession) -> str | None:
    entries = _collect_handoff_entries(session.history)
    if not entries:
        return None
    lines = [
        "Visible conversation handoff from the lightweight roleplay layer.", "",
        "The current user request follows immediately after this handoff.",
        "Use the visible context below to resolve references such as 'that script', 'the previous result', or 'the list above'.",
        "Treat these messages as user-visible conversation context. If they mention files, memory, schedules, or tool results, verify them with tools before relying on them.",
        f"Session name: {session.name}", "", "Recent visible messages:",
    ]
    for index, entry in enumerate(entries, start=1):
        lines.extend((f'<visible_message index="{index}" role="{entry.role}">', entry.content, "</visible_message>", ""))
    return "\n".join(lines).strip()


async def pending_user_input_job_policy(
    job_store: ConversationJobStore,
    session_name: str,
    pending_user_input: dict[str, Any],
) -> SessionExecutionPolicy:
    job_id = str(pending_user_input.get("job_id", "")).strip()
    job = await job_store.get(job_id) if job_id else None
    if (
        job is None
        or job.session_name != normalize_session_name(session_name)
        or job.status != "waiting_for_input"
    ):
        return SessionExecutionPolicy(privacy_mode=True)
    return SessionExecutionPolicy.from_snapshot(job.policy_snapshot, fail_closed=True)


def normalize_pending_user_input(
    value: dict[str, Any] | None,
    *,
    include_job_id: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    prompt = str(value.get("prompt", "")).strip()
    if not prompt:
        return None
    raw_choices = value.get("choices", [])
    choices = [str(choice).strip() for choice in raw_choices if str(choice).strip()] if isinstance(raw_choices, list) else []
    normalized: dict[str, Any] = {
        "prompt": prompt,
        "choices": choices,
        "why_needed": str(value.get("why_needed", "")).strip(),
    }
    if include_job_id:
        normalized["job_id"] = str(value.get("job_id", "")).strip()
    return normalized


def pending_user_input_from_metadata(metadata: dict[str, object] | None) -> dict[str, Any] | None:
    if not isinstance(metadata, dict):
        return None
    value = metadata.get(PENDING_USER_INPUT_METADATA_KEY)
    return normalize_pending_user_input(dict(value), include_job_id=True) if isinstance(value, dict) else None


def set_pending_user_input(metadata: dict[str, object], pending_user_input: dict[str, Any]) -> dict[str, object]:
    next_metadata = dict(metadata or {})
    next_metadata[PENDING_USER_INPUT_METADATA_KEY] = dict(pending_user_input)
    return next_metadata


def clear_pending_user_input(metadata: dict[str, object]) -> dict[str, object]:
    next_metadata = dict(metadata or {})
    next_metadata.pop(PENDING_USER_INPUT_METADATA_KEY, None)
    return next_metadata


def build_pending_user_input_continuation_text(pending_user_input: dict[str, Any] | None) -> str | None:
    normalized = normalize_pending_user_input(pending_user_input)
    if normalized is None:
        return None
    lines = [
        "The previous agent run paused to request missing information.",
        "Treat the current user message as the latest reply to that request or as a new instruction that supersedes it.",
        "Continue the task with the hidden agent history from the previous run.", "",
        "Pending user input request:", normalized["prompt"],
    ]
    choices = normalized.get("choices") or []
    if choices:
        lines.extend(("", "Suggested choices:", *(f"- {choice}" for choice in choices)))
    why_needed = str(normalized.get("why_needed", "")).strip()
    if why_needed:
        lines.extend(("", "Why this was needed:", why_needed))
    return "\n".join(lines).strip()


def _collect_handoff_entries(history: list[LLMMessage]) -> list[_HandoffEntry]:
    selected: list[_HandoffEntry] = []
    remaining_chars = AGENT_HANDOFF_MAX_TOTAL_CHARS
    for message in reversed(history):
        if message.role not in {"user", "assistant"}:
            continue
        content = message.content_text.strip()
        if not content or remaining_chars <= 0:
            continue
        trimmed = _trim_handoff_content(content, max_chars=min(AGENT_HANDOFF_MAX_MESSAGE_CHARS, remaining_chars))
        if not trimmed:
            continue
        selected.append(_HandoffEntry(role=message.role, content=trimmed))
        remaining_chars -= len(trimmed)
        if len(selected) >= AGENT_HANDOFF_MAX_MESSAGES:
            break
    selected.reverse()
    return selected


def _trim_handoff_content(content: str, *, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    stripped = content.strip()
    if len(stripped) <= max_chars:
        return stripped
    if max_chars <= 16:
        return stripped[:max_chars]
    return stripped[: max_chars - 16].rstrip() + "\n...[truncated]"
