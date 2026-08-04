from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..secrets import SecretConfigurationError, normalize_secret_reference
from ..tools import ToolPermission, ToolRisk


MCP_PROFILE_VERSION = 1
MAX_MCP_PROFILES = 64
MAX_MCP_PROFILE_NAME_LENGTH = 128
MAX_MCP_TOOL_COUNT = 100
MAX_MCP_TOOL_DESCRIPTION_LENGTH = 2 * 1024
MAX_MCP_TOOL_SCHEMA_BYTES = 32 * 1024
MAX_MCP_TOOL_SCHEMA_DEPTH = 16
MAX_MCP_TOOL_SCHEMA_NODES = 2048
MAX_MCP_ARGUMENT_COUNT = 32
MAX_MCP_ARGUMENT_LENGTH = 1024
MIN_MCP_TIMEOUT_SECONDS = 1.0
MAX_MCP_TIMEOUT_SECONDS = 120.0
DEFAULT_MCP_TIMEOUT_SECONDS = 15.0
MIN_MCP_OUTPUT_BYTES = 1024
MAX_MCP_OUTPUT_BYTES = 256 * 1024
DEFAULT_MCP_OUTPUT_BYTES = 32 * 1024

_PROFILE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{2,63}$")
_TOOL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_ENV_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_SECRET_ARGUMENT_PATTERN = re.compile(
    r"(?:api[_-]?key|authorization|bearer|password|secret|token)\s*=",
    re.IGNORECASE,
)
_SECRET_HEADER_PATTERN = re.compile(
    r"(?:authorization|proxy-authorization|x-api-key)[\"']?\s*:",
    re.IGNORECASE,
)
_BEARER_VALUE_PATTERN = re.compile(r"\bbearer\s+\S+", re.IGNORECASE)
_ALLOWED_MCP_RISKS = frozenset({ToolRisk.EXTERNAL, ToolRisk.SYSTEM})


class MCPProfileValidationError(ValueError):
    """Raised when an MCP profile or discovered tool is unsafe or invalid."""


@dataclass(frozen=True, slots=True)
class MCPDiscoveredTool:
    name: str
    description: str
    input_schema: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: object) -> "MCPDiscoveredTool":
        if isinstance(raw, cls):
            raw = raw.to_dict()
        if not isinstance(raw, dict):
            raise MCPProfileValidationError("Discovered MCP tool must be an object")
        return cls(
            name=normalize_mcp_tool_name(raw.get("name")),
            description=normalize_mcp_tool_description(raw.get("description", "")),
            input_schema=normalize_mcp_tool_schema(raw.get("input_schema", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


@dataclass(frozen=True, slots=True)
class MCPAllowedTool:
    name: str
    risk: ToolRisk
    permissions: frozenset[ToolPermission]

    @classmethod
    def from_dict(cls, raw: object) -> "MCPAllowedTool":
        if isinstance(raw, cls):
            raw = raw.to_dict()
        if not isinstance(raw, dict):
            raise MCPProfileValidationError("Allowed MCP tool must be an object")
        name = normalize_mcp_tool_name(raw.get("name"))
        try:
            risk = ToolRisk(str(raw.get("risk", "")))
        except ValueError as exc:
            raise MCPProfileValidationError(
                "Allowed MCP tool risk must be external or system"
            ) from exc
        if risk not in _ALLOWED_MCP_RISKS:
            raise MCPProfileValidationError(
                "Allowed MCP tool risk must be external or system"
            )

        raw_permissions = raw.get("permissions", [])
        if not isinstance(raw_permissions, list):
            raise MCPProfileValidationError("MCP tool permissions must be a list")
        permissions: set[ToolPermission] = set()
        try:
            for value in raw_permissions:
                permissions.add(ToolPermission(str(value)))
        except ValueError as exc:
            raise MCPProfileValidationError(
                "MCP tool permissions contain an unknown value"
            ) from exc
        permissions.add(ToolPermission.CALL_MCP)
        return cls(name=name, risk=risk, permissions=frozenset(permissions))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "risk": self.risk.value,
            "permissions": sorted(permission.value for permission in self.permissions),
        }


@dataclass(frozen=True, slots=True)
class MCPServerProfile:
    profile_id: str
    name: str
    transport: str
    enabled: bool
    url: str
    command: str
    args: tuple[str, ...]
    cwd: str
    secret_ref: str
    secret_env_name: str
    timeout_seconds: float
    max_output_bytes: int
    allowed_tools: tuple[MCPAllowedTool, ...]
    discovered_tools: tuple[MCPDiscoveredTool, ...]
    revision: int
    created_at: str
    updated_at: str
    last_discovered_at: str

    @classmethod
    def from_dict(cls, raw: object) -> "MCPServerProfile":
        if not isinstance(raw, dict):
            raise MCPProfileValidationError("MCP server profile must be an object")
        enabled = raw.get("enabled", False)
        if not isinstance(enabled, bool):
            raise MCPProfileValidationError("MCP profile enabled must be a boolean")
        transport = normalize_mcp_transport(raw.get("transport"))
        discovered_tools = normalize_discovered_tools(raw.get("discovered_tools", []))
        allowed_tools = normalize_allowed_tools(
            raw.get("allowed_tools", []),
            discovered_tools=discovered_tools,
        )
        if transport == "stdio" and any(
            tool.risk is not ToolRisk.SYSTEM for tool in allowed_tools
        ):
            raise MCPProfileValidationError("stdio MCP tools require system risk")
        url = normalize_mcp_url(
            raw.get("url", ""),
            required=transport == "streamable_http",
        )
        secret_ref = normalize_secret_ref(raw.get("secret_ref", ""))
        if (
            transport == "streamable_http"
            and secret_ref
            and urlparse(url).scheme.lower() != "https"
        ):
            raise MCPProfileValidationError(
                "Streamable HTTP MCP profiles with secret_ref require HTTPS"
            )
        return cls(
            profile_id=normalize_mcp_profile_id(raw.get("profile_id")),
            name=normalize_mcp_profile_name(raw.get("name")),
            transport=transport,
            enabled=enabled,
            url=url,
            command=normalize_mcp_command(
                raw.get("command", ""),
                required=transport == "stdio",
            ),
            args=normalize_mcp_args(raw.get("args", [])),
            cwd=normalize_mcp_cwd(raw.get("cwd", "")),
            secret_ref=secret_ref,
            secret_env_name=normalize_secret_env_name(
                raw.get("secret_env_name", ""),
                required=transport == "stdio" and bool(secret_ref),
            ),
            timeout_seconds=normalize_timeout_seconds(
                raw.get("timeout_seconds", DEFAULT_MCP_TIMEOUT_SECONDS)
            ),
            max_output_bytes=normalize_max_output_bytes(
                raw.get("max_output_bytes", DEFAULT_MCP_OUTPUT_BYTES)
            ),
            allowed_tools=allowed_tools,
            discovered_tools=discovered_tools,
            revision=normalize_revision(raw.get("revision", 1)),
            created_at=normalize_timestamp(raw.get("created_at", "")),
            updated_at=normalize_timestamp(raw.get("updated_at", "")),
            last_discovered_at=normalize_optional_timestamp(
                raw.get("last_discovered_at", "")
            ),
        )

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "url": self.url,
            "command": self.command,
            "args": list(self.args),
            "cwd": self.cwd,
            "secret_ref": self.secret_ref,
            "secret_env_name": self.secret_env_name,
            "timeout_seconds": self.timeout_seconds,
            "max_output_bytes": self.max_output_bytes,
            "allowed_tools": [tool.to_dict() for tool in self.allowed_tools],
            "discovered_tools": [tool.to_dict() for tool in self.discovered_tools],
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "last_discovered_at": self.last_discovered_at,
        }

    def to_public_dict(self, *, secret_configured: bool) -> dict[str, Any]:
        payload = self.to_storage_dict()
        payload.pop("secret_ref", None)
        payload["secret_configured"] = bool(secret_configured)
        return payload

    def discovered_tool(self, name: str) -> MCPDiscoveredTool | None:
        normalized_name = normalize_mcp_tool_name(name)
        return next(
            (tool for tool in self.discovered_tools if tool.name == normalized_name),
            None,
        )


def normalize_discovered_tools(raw: object) -> tuple[MCPDiscoveredTool, ...]:
    if not isinstance(raw, (list, tuple)):
        raise MCPProfileValidationError("Discovered MCP tools must be a list")
    if len(raw) > MAX_MCP_TOOL_COUNT:
        raise MCPProfileValidationError("MCP server exposes too many tools")
    tools = tuple(MCPDiscoveredTool.from_dict(item) for item in raw)
    _reject_duplicate_tool_names(tool.name for tool in tools)
    return tools


def normalize_allowed_tools(
    raw: object,
    *,
    discovered_tools: tuple[MCPDiscoveredTool, ...],
) -> tuple[MCPAllowedTool, ...]:
    if not isinstance(raw, (list, tuple)):
        raise MCPProfileValidationError("Allowed MCP tools must be a list")
    if len(raw) > MAX_MCP_TOOL_COUNT:
        raise MCPProfileValidationError("MCP tool allowlist is too large")
    tools = tuple(MCPAllowedTool.from_dict(item) for item in raw)
    _reject_duplicate_tool_names(tool.name for tool in tools)
    discovered_names = {tool.name for tool in discovered_tools}
    unknown = sorted(tool.name for tool in tools if tool.name not in discovered_names)
    if unknown:
        raise MCPProfileValidationError(
            f"MCP tool allowlist contains undiscovered tools: {', '.join(unknown)}"
        )
    return tools


def normalize_mcp_profile_id(value: object) -> str:
    cleaned = str(value or "").strip().lower()
    if not _PROFILE_ID_PATTERN.fullmatch(cleaned):
        raise MCPProfileValidationError("MCP profile id is invalid")
    return cleaned


def normalize_mcp_profile_name(value: object) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or len(cleaned) > MAX_MCP_PROFILE_NAME_LENGTH:
        raise MCPProfileValidationError("MCP profile name is invalid")
    if any(ord(character) < 32 for character in cleaned):
        raise MCPProfileValidationError("MCP profile name contains control characters")
    return cleaned


def normalize_mcp_transport(value: object) -> str:
    cleaned = str(value or "").strip().lower()
    if cleaned not in {"streamable_http", "stdio"}:
        raise MCPProfileValidationError(
            "MCP transport must be streamable_http or stdio"
        )
    return cleaned


def normalize_mcp_url(value: object, *, required: bool) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        if required:
            raise MCPProfileValidationError("Streamable HTTP MCP URL is required")
        return ""
    if len(cleaned) > 2048:
        raise MCPProfileValidationError("MCP URL is too long")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise MCPProfileValidationError("MCP URL must be absolute HTTP(S)")
    if parsed.username or parsed.password:
        raise MCPProfileValidationError("MCP URL must not contain credentials")
    return cleaned


def normalize_mcp_command(value: object, *, required: bool) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        if required:
            raise MCPProfileValidationError("stdio MCP command is required")
        return ""
    if len(cleaned) > 1024 or "\x00" in cleaned:
        raise MCPProfileValidationError("stdio MCP command is invalid")
    if not Path(cleaned).is_absolute():
        raise MCPProfileValidationError("stdio MCP command must be an absolute path")
    return cleaned


def normalize_mcp_args(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise MCPProfileValidationError("stdio MCP arguments must be a list")
    if len(value) > MAX_MCP_ARGUMENT_COUNT:
        raise MCPProfileValidationError("stdio MCP argument list is too large")
    arguments: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise MCPProfileValidationError("stdio MCP arguments must be text")
        if len(item) > MAX_MCP_ARGUMENT_LENGTH or "\x00" in item:
            raise MCPProfileValidationError("stdio MCP argument is invalid")
        if (
            _SECRET_ARGUMENT_PATTERN.search(item)
            or _looks_like_secret_flag(item)
            or _SECRET_HEADER_PATTERN.search(item)
            or _BEARER_VALUE_PATTERN.search(item)
        ):
            raise MCPProfileValidationError(
                "stdio MCP arguments must use secret_ref instead of inline secrets"
            )
        arguments.append(item)
    return tuple(arguments)


def _looks_like_secret_flag(value: str) -> bool:
    flag = value.strip()
    if not flag.startswith("-"):
        return False
    name = flag.lstrip("-")
    if not name or "=" in name:
        return False
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", name)
    tokens = tuple(token.lower() for token in re.split(r"[^A-Za-z0-9]+", words) if token)
    compact = "".join(tokens)
    if any(
        token in {
            "authorization",
            "bearer",
            "credential",
            "credentials",
            "password",
            "secret",
            "token",
        }
        for token in tokens
    ):
        return True
    return compact.endswith(
        (
            "apikey",
            "authorization",
            "bearer",
            "credential",
            "credentials",
            "password",
            "secret",
            "token",
        )
    )


def normalize_mcp_cwd(value: object) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 1024 or "\x00" in cleaned or not Path(cleaned).is_absolute():
        raise MCPProfileValidationError("stdio MCP cwd must be an absolute path")
    return cleaned


def normalize_secret_ref(value: object) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    try:
        return normalize_secret_reference(cleaned)
    except SecretConfigurationError:
        raise MCPProfileValidationError("MCP secret_ref is invalid") from None


def normalize_secret_env_name(value: object, *, required: bool) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        if required:
            raise MCPProfileValidationError(
                "stdio MCP secret_env_name is required with secret_ref"
            )
        return ""
    if not _ENV_NAME_PATTERN.fullmatch(cleaned):
        raise MCPProfileValidationError("stdio MCP secret_env_name is invalid")
    return cleaned


def normalize_timeout_seconds(value: object) -> float:
    if isinstance(value, bool):
        raise MCPProfileValidationError("MCP timeout is invalid")
    try:
        timeout = float(value)
    except (TypeError, ValueError) as exc:
        raise MCPProfileValidationError("MCP timeout is invalid") from exc
    if not MIN_MCP_TIMEOUT_SECONDS <= timeout <= MAX_MCP_TIMEOUT_SECONDS:
        raise MCPProfileValidationError("MCP timeout is outside the supported range")
    return timeout


def normalize_max_output_bytes(value: object) -> int:
    if isinstance(value, bool):
        raise MCPProfileValidationError("MCP output limit is invalid")
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise MCPProfileValidationError("MCP output limit is invalid") from exc
    if not MIN_MCP_OUTPUT_BYTES <= limit <= MAX_MCP_OUTPUT_BYTES:
        raise MCPProfileValidationError(
            "MCP output limit is outside the supported range"
        )
    return limit


def normalize_mcp_tool_name(value: object) -> str:
    cleaned = str(value or "").strip()
    if not _TOOL_NAME_PATTERN.fullmatch(cleaned):
        raise MCPProfileValidationError("MCP tool name is invalid")
    return cleaned


def normalize_mcp_tool_description(value: object) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > MAX_MCP_TOOL_DESCRIPTION_LENGTH:
        raise MCPProfileValidationError("MCP tool description is too long")
    if any(ord(character) < 9 for character in cleaned):
        raise MCPProfileValidationError(
            "MCP tool description contains control characters"
        )
    return cleaned


def normalize_mcp_tool_schema(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise MCPProfileValidationError("MCP tool input schema must be an object")
    schema = dict(value)
    if schema.get("type") not in {None, "object"}:
        raise MCPProfileValidationError("MCP tool input schema root must be an object")
    _validate_schema_tree(schema)
    try:
        encoded = json.dumps(
            schema,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise MCPProfileValidationError("MCP tool input schema is not valid JSON") from exc
    if len(encoded) > MAX_MCP_TOOL_SCHEMA_BYTES:
        raise MCPProfileValidationError("MCP tool input schema is too large")
    return schema


def _validate_schema_tree(schema: dict[str, Any]) -> None:
    node_count = 0
    pending: list[tuple[Any, int]] = [(schema, 0)]
    while pending:
        value, depth = pending.pop()
        node_count += 1
        if node_count > MAX_MCP_TOOL_SCHEMA_NODES:
            raise MCPProfileValidationError("MCP tool input schema is too complex")
        if depth > MAX_MCP_TOOL_SCHEMA_DEPTH:
            raise MCPProfileValidationError("MCP tool input schema is too deep")
        if isinstance(value, dict):
            if "$ref" in value or "$dynamicRef" in value:
                raise MCPProfileValidationError(
                    "MCP tool input schema must not contain references"
                )
            pending.extend((item, depth + 1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth + 1) for item in value)


def normalize_revision(value: object) -> int:
    if isinstance(value, bool):
        raise MCPProfileValidationError("MCP profile revision is invalid")
    try:
        revision = int(value)
    except (TypeError, ValueError) as exc:
        raise MCPProfileValidationError("MCP profile revision is invalid") from exc
    if revision < 1:
        raise MCPProfileValidationError("MCP profile revision is invalid")
    return revision


def normalize_timestamp(value: object) -> str:
    cleaned = normalize_optional_timestamp(value)
    return cleaned or utc_now_iso()


def normalize_optional_timestamp(value: object) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) > 64:
        raise MCPProfileValidationError("MCP profile timestamp is invalid")
    try:
        datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise MCPProfileValidationError("MCP profile timestamp is invalid") from exc
    return cleaned


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reject_duplicate_tool_names(names) -> None:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for name in names:
        if name in seen:
            duplicates.add(name)
        seen.add(name)
    if duplicates:
        raise MCPProfileValidationError(
            f"MCP tool names must be unique: {', '.join(sorted(duplicates))}"
        )


__all__ = [
    "DEFAULT_MCP_OUTPUT_BYTES",
    "DEFAULT_MCP_TIMEOUT_SECONDS",
    "MAX_MCP_PROFILES",
    "MAX_MCP_TOOL_COUNT",
    "MCPAllowedTool",
    "MCPDiscoveredTool",
    "MCPProfileValidationError",
    "MCPServerProfile",
    "MCP_PROFILE_VERSION",
    "normalize_allowed_tools",
    "normalize_discovered_tools",
    "normalize_mcp_args",
    "normalize_mcp_command",
    "normalize_mcp_cwd",
    "normalize_mcp_profile_id",
    "normalize_mcp_profile_name",
    "normalize_mcp_tool_name",
    "normalize_mcp_transport",
    "normalize_mcp_url",
    "normalize_max_output_bytes",
    "normalize_secret_env_name",
    "normalize_secret_ref",
    "normalize_timeout_seconds",
    "utc_now_iso",
]
