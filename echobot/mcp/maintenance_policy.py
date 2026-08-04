from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Literal, Mapping


MCPMaintenanceHTTPScope = Literal["private", "public"]


@dataclass(frozen=True, slots=True)
class MCPMaintenancePolicy:
    enabled: bool = False
    http_scope: MCPMaintenanceHTTPScope = "private"
    stdio_enabled: bool = False

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
    ) -> "MCPMaintenancePolicy":
        source = os.environ if environ is None else environ
        return cls(
            enabled=_parse_bool(
                source.get("ECHOBOT_MCP_MAINTENANCE_ENABLED"),
                default=False,
            ),
            http_scope=_parse_http_scope(
                source.get("ECHOBOT_MCP_MAINTENANCE_HTTP_SCOPE")
            ),
            stdio_enabled=_parse_bool(
                source.get("ECHOBOT_MCP_MAINTENANCE_STDIO_ENABLED"),
                default=False,
            ),
        )


def _parse_bool(raw_value: str | None, *, default: bool) -> bool:
    if raw_value is None:
        return default
    cleaned = raw_value.strip().lower()
    if not cleaned:
        return default
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    return False


def _parse_http_scope(raw_value: str | None) -> MCPMaintenanceHTTPScope:
    cleaned = (raw_value or "").strip().lower()
    if cleaned == "public":
        return "public"
    return "private"


__all__ = ["MCPMaintenancePolicy", "MCPMaintenanceHTTPScope"]
