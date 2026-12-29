"""Result types shared by live sessions and approval recovery."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..agent import AgentRunResult
from ..models import LLMMessage
from .sessions import ChatSession


@dataclass(slots=True)
class SessionRunResult:
    session: ChatSession
    agent_result: AgentRunResult
    trace_run_id: str | None = None


@dataclass(slots=True)
class ApprovedToolDispatch:
    session: ChatSession
    continued_messages: list[LLMMessage]
    outbound_content_blocks: list[dict[str, Any]]
    step: int
    tool_call_id: str
    result_sha256: str
    status: str = "completed"
    pending_user_input: dict[str, Any] = field(default_factory=dict)
