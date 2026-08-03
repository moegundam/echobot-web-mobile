from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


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


@dataclass(slots=True, frozen=True)
class ToolPolicyDecision:
    outcome: ToolPolicyOutcome
    reason: str


class ToolPolicy:
    """Evaluates runtime policy independently from model instructions."""

    _NETWORK_PERMISSIONS = frozenset(
        {
            ToolPermission.NETWORK_PUBLIC,
            ToolPermission.NETWORK_PRIVATE,
        }
    )

    def evaluate(
        self,
        descriptor: ToolDescriptor,
        context: ToolExecutionContext,
    ) -> ToolPolicyDecision:
        role = str(context.access_role or "").strip().lower()
        route_mode = str(context.route_mode or "").strip().lower()

        if descriptor.risk is ToolRisk.UNCLASSIFIED:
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
        if context.privacy_mode and descriptor.permissions & self._NETWORK_PERMISSIONS:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Privacy mode blocks network tools.",
            )
        if descriptor.risk is ToolRisk.SYSTEM and not context.allow_system_tools:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "System tools are disabled by runtime policy.",
            )
        if context.scheduled_context and descriptor.risk in {
            ToolRisk.WRITE,
            ToolRisk.EXTERNAL,
            ToolRisk.SYSTEM,
        }:
            return ToolPolicyDecision(
                ToolPolicyOutcome.DENY,
                "Scheduled runs cannot execute approval-gated tools.",
            )
        if descriptor.risk in {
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


__all__ = [
    "ToolDescriptor",
    "ToolExecutionContext",
    "ToolPermission",
    "ToolPolicy",
    "ToolPolicyDecision",
    "ToolPolicyOutcome",
    "ToolRisk",
]
