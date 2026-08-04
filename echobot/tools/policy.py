from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from contextlib import contextmanager
from contextvars import ContextVar
from collections.abc import Iterator


class ToolRisk(str, Enum):
    UNCLASSIFIED = "unclassified"
    READ = "read"
    WRITE = "write"
    EXTERNAL = "external"
    SYSTEM = "system"


class ToolPermission(str, Enum):
    READ_WORKSPACE = "read_workspace"
    WRITE_WORKSPACE = "write_workspace"
    NETWORK_PUBLIC = "network_public"
    NETWORK_PRIVATE = "network_private"
    EXECUTE_COMMAND = "execute_command"
    MANAGE_SCHEDULES = "manage_schedules"
    READ_MEMORY = "read_memory"
    READ_ATTACHMENTS = "read_attachments"
    SEND_ATTACHMENTS = "send_attachments"
    REQUEST_USER_INPUT = "request_user_input"
    CALL_MCP = "call_mcp"


class ToolPolicyOutcome(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(slots=True, frozen=True)
class ToolDescriptor:
    name: str
    risk: ToolRisk = ToolRisk.UNCLASSIFIED
    permissions: frozenset[ToolPermission] = frozenset()
    source: str = "unknown"


@dataclass(slots=True, frozen=True)
class ToolExecutionContext:
    user_id: str
    access_role: str
    session_name: str
    run_id: str
    step_id: str = "0"
    route_mode: str = "force_agent"
    privacy_mode: bool = False
    scheduled_context: bool = False
    allow_system_tools: bool = False
    approval_id: str | None = None

    def with_approval(self, approval_id: str) -> "ToolExecutionContext":
        return replace(self, approval_id=str(approval_id or "").strip() or None)

    def with_step(self, step: int | str) -> "ToolExecutionContext":
        return replace(self, step_id=str(step))


_CURRENT_TOOL_EXECUTION_CONTEXT: ContextVar[ToolExecutionContext | None] = (
    ContextVar("echobot_tool_execution_context", default=None)
)


@contextmanager
def bind_tool_execution_context(
    context: ToolExecutionContext | None,
) -> Iterator[None]:
    token = _CURRENT_TOOL_EXECUTION_CONTEXT.set(context)
    try:
        yield
    finally:
        _CURRENT_TOOL_EXECUTION_CONTEXT.reset(token)


def current_tool_execution_context() -> ToolExecutionContext | None:
    return _CURRENT_TOOL_EXECUTION_CONTEXT.get()


@dataclass(slots=True, frozen=True)
class ToolPolicyDecision:
    outcome: ToolPolicyOutcome
    reason: str


class ToolPolicy:
    """Evaluates runtime policy independently from model instructions."""

    _PRIVACY_BLOCKED_PERMISSIONS = frozenset(
        {
            ToolPermission.NETWORK_PUBLIC,
            ToolPermission.NETWORK_PRIVATE,
            ToolPermission.CALL_MCP,
        }
    )
    _WRITE_PERMISSIONS = frozenset(
        {
            ToolPermission.WRITE_WORKSPACE,
            ToolPermission.MANAGE_SCHEDULES,
        }
    )
    _EXTERNAL_PERMISSIONS = frozenset(
        {
            ToolPermission.NETWORK_PUBLIC,
            ToolPermission.NETWORK_PRIVATE,
            ToolPermission.SEND_ATTACHMENTS,
            ToolPermission.CALL_MCP,
        }
    )

    def evaluate(
        self,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
    ) -> ToolPolicyDecision:
        role = str(context.access_role or "").strip().lower()
        route_mode = str(context.route_mode or "").strip().lower()
        normalized = _normalize_descriptor(descriptor)
        if isinstance(normalized, str):
            return ToolPolicyDecision(ToolPolicyOutcome.DENY, normalized)
        risk, permissions = normalized

        if risk is ToolRisk.UNCLASSIFIED:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Tool must be classified before policy-controlled execution.",
            )
        if route_mode == "chat_only":
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "chat_only sessions cannot execute tools.",
            )
        if role not in {"operator", "admin"}:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "The current access role cannot execute tools.",
            )
        risk_error = self._risk_floor_error(risk, permissions)
        if risk_error:
            return ToolPolicyDecision(ToolPolicyOutcome.DENY, risk_error)
        if context.privacy_mode and permissions & self._PRIVACY_BLOCKED_PERMISSIONS:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Privacy mode blocks external tool connections.",
            )
        if risk is ToolRisk.SYSTEM and role != "admin":
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "System tools require the admin role.",
            )
        if risk is ToolRisk.SYSTEM and not context.allow_system_tools:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "System tools are disabled by runtime policy.",
            )
        if context.scheduled_context and ToolPermission.REQUEST_USER_INPUT in permissions:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Scheduled runs cannot pause for interactive user input.",
            )
        if context.scheduled_context and risk in {
            ToolRisk.WRITE,
            ToolRisk.EXTERNAL,
            ToolRisk.SYSTEM,
        }:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Scheduled runs cannot execute approval-gated tools.",
            )
        if risk in {
            ToolRisk.WRITE,
            ToolRisk.EXTERNAL,
            ToolRisk.SYSTEM,
        }:
            return ToolPolicyDecision(
                ToolPolicyOutcome.REQUIRE_APPROVAL,
                "Tool execution requires an approval bound to this run and arguments.",
            )
        return ToolPolicyDecision(
            ToolPolicyOutcome.ALLOW,
            "Tool is allowed by runtime policy.",
        )

    def approval_actor_role(self, descriptor: ToolDescriptor) -> str:
        normalized = _normalize_descriptor(descriptor)
        if isinstance(normalized, str):
            return "admin"
        risk, _permissions = normalized
        return "admin" if risk is ToolRisk.SYSTEM else "operator"

    def _risk_floor_error(
        self,
        risk: ToolRisk,
        permissions: frozenset[ToolPermission],
    ) -> str:
        if (
            ToolPermission.EXECUTE_COMMAND in permissions
            and risk is not ToolRisk.SYSTEM
        ):
            return "Tool risk is lower than its execute-command permission."
        if permissions & self._WRITE_PERMISSIONS and risk not in {
            ToolRisk.WRITE,
            ToolRisk.SYSTEM,
        }:
            return "Tool risk is lower than its write permission."
        if permissions & self._EXTERNAL_PERMISSIONS and risk not in {
            ToolRisk.EXTERNAL,
            ToolRisk.SYSTEM,
        }:
            return "Tool risk is lower than its external-side-effect permission."
        return ""


def _normalize_descriptor(
    descriptor: ToolDescriptor,
) -> tuple[ToolRisk, frozenset[ToolPermission]] | str:
    try:
        risk = ToolRisk(descriptor.risk)
    except (TypeError, ValueError):
        return "Tool descriptor has an invalid risk classification."

    permissions: set[ToolPermission] = set()
    try:
        for permission in descriptor.permissions:
            permissions.add(ToolPermission(permission))
    except (TypeError, ValueError):
        return "Tool descriptor has an invalid permission classification."
    return risk, frozenset(permissions)


__all__ = [
    "ToolDescriptor",
    "ToolExecutionContext",
    "ToolPermission",
    "ToolPolicy",
    "ToolPolicyDecision",
    "ToolPolicyOutcome",
    "ToolRisk",
    "bind_tool_execution_context",
    "current_tool_execution_context",
]
