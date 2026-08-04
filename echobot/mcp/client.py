"""Small, policy-neutral transport adapter for MCP SDK v2 clients.

This module deliberately does not decide whether a tool is allowed to run.
It only connects to a pre-validated server profile, discovers tools, and
normalizes untrusted MCP output for the existing EchoBot tool policy layer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import sys
from collections.abc import AsyncIterator, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mcp import Client, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import httpx2, streamable_http_client
import httpcore2

from ..network import is_trusted_private_address, validate_http_url
from ..secrets import SecretStore, SecretStoreError
from .maintenance_policy import MCPMaintenancePolicy
from .models import (
    MAX_MCP_TOOL_COUNT,
    MCPDiscoveredTool,
    MCPProfileValidationError,
    MCPServerProfile,
    normalize_mcp_tool_name,
)


MAX_MCP_CALL_ARGUMENT_BYTES = 64 * 1024
MAX_MCP_JSON_DEPTH = 32
MAX_MCP_JSON_NODES = 10_000
MAX_MCP_WIRE_RESPONSE_BYTES = 1 * 1024 * 1024

_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_USE_PREFIX = ipaddress.IPv6Network("64:ff9b:1::/48")


_MCP_CLIENT_ERROR_CODES = frozenset(
    {
        "connection_failed",
        "discovery_cursor_cycle",
        "discovery_failed",
        "discovery_invalid",
        "discovery_limit_exceeded",
        "http_url_rejected",
        "maintenance_disabled",
        "output_too_large",
        "profile_disabled",
        "request_timeout",
        "secret_configuration_invalid",
        "secret_not_configured",
        "secret_unavailable",
        "stdio_command_rejected",
        "stdio_cwd_rejected",
        "tool_arguments_invalid",
        "tool_call_failed",
        "tool_name_invalid",
        "tool_not_allowed",
        "tool_result_invalid",
        "tool_result_unsupported_content",
        "transport_not_supported",
    }
)


class MCPClientError(RuntimeError):
    """A stable, sanitized MCP adapter failure.

    The code is intentionally the only detail exposed to callers.  Transport
    errors can contain server URLs, command arguments, credentials, or server
    response content, so they must never be carried into this exception.
    """

    def __init__(self, code: str) -> None:
        if code not in _MCP_CLIENT_ERROR_CODES:
            raise ValueError("MCP client error code is invalid")
        self.code = code
        super().__init__(f"MCP client error: {code}")

    def __repr__(self) -> str:
        return f"MCPClientError(code={self.code!r})"


@runtime_checkable
class MCPClientProtocol(Protocol):
    """The subset of an MCP SDK client used by EchoBot."""

    async def list_tools(self, *, cursor: str | None = None) -> Any:
        """Return one MCP tool-list page."""

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> Any:
        """Call a discovered MCP tool."""


@runtime_checkable
class MCPClientFactoryProtocol(Protocol):
    """Factory contract that allows the policy layer to use a fake transport."""

    def connect(
        self,
        profile: MCPServerProfile,
        *,
        maintenance: bool = False,
    ) -> AbstractAsyncContextManager[MCPClientProtocol]:
        """Connect to one configured MCP server."""

    def check_maintenance_access(
        self,
        profile: MCPServerProfile,
    ) -> None:
        """Validate maintenance-time transport access without opening a connection."""

    async def list_tools(
        self,
        profile: MCPServerProfile,
        *,
        maintenance: bool = False,
    ) -> tuple[MCPDiscoveredTool, ...]:
        """Discover every tool page from one MCP server."""

    async def call_tool(
        self,
        profile: MCPServerProfile,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Call one MCP tool and return normalized untrusted output."""


class OfficialMCPClientFactory:
    """Connect server profiles through the official MCP Python SDK v2."""

    def __init__(
        self,
        secret_store: SecretStore,
        *,
        allow_private_network: bool,
        stdio_workspace: Path,
        allowed_stdio_commands: Iterable[Path],
        maintenance_policy: MCPMaintenancePolicy | None = None,
    ) -> None:
        self._secret_store = secret_store
        self._allow_private_network = bool(allow_private_network)
        self._stdio_workspace = Path(stdio_workspace).resolve(strict=False)
        self._allowed_stdio_commands = frozenset(
            _resolve_allowed_command(command) for command in allowed_stdio_commands
        )
        self._maintenance_policy = maintenance_policy or MCPMaintenancePolicy()

    def check_maintenance_access(
        self,
        profile: MCPServerProfile,
    ) -> None:
        if not self._maintenance_policy.enabled:
            raise MCPClientError("maintenance_disabled")
        try:
            if profile.transport == "streamable_http":
                self._validate_maintenance_http_url(profile.url)
                return
            if profile.transport == "stdio":
                if not self._maintenance_policy.stdio_enabled:
                    raise MCPClientError("maintenance_disabled")
                self._validated_stdio_command(profile.command)
                self._validated_stdio_cwd(profile.cwd)
                return
            raise MCPClientError("transport_not_supported")
        except MCPClientError:
            raise
        except ValueError:
            raise MCPClientError("http_url_rejected") from None
        except Exception:
            raise MCPClientError("http_url_rejected") from None

    @asynccontextmanager
    async def connect(
        self,
        profile: MCPServerProfile,
        *,
        maintenance: bool = False,
    ) -> AsyncIterator[MCPClientProtocol]:
        """Open one profile without exposing transport implementation details."""
        if not profile.enabled:
            raise MCPClientError("profile_disabled")
        if maintenance:
            self.check_maintenance_access(profile)

        secret = await asyncio.to_thread(self._resolve_secret, profile)
        if profile.transport == "streamable_http":
            async with self._connect_streamable_http(
                profile,
                secret,
                maintenance=maintenance,
            ) as client:
                yield client
            return
        if profile.transport == "stdio":
            async with self._connect_stdio(profile, secret) as client:
                yield client
            return
        raise MCPClientError("transport_not_supported")

    async def list_tools(
        self,
        profile: MCPServerProfile,
        *,
        maintenance: bool = False,
    ) -> tuple[MCPDiscoveredTool, ...]:
        """Fetch every tool page, with bounded pagination and strict schemas."""
        discovered: list[MCPDiscoveredTool] = []
        discovered_names: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: str | None = None

        try:
            async with asyncio.timeout(profile.timeout_seconds):
                async with self.connect(profile, maintenance=maintenance) as client:
                    page_count = 0
                    while True:
                        page_count += 1
                        if page_count > MAX_MCP_TOOL_COUNT:
                            raise MCPClientError("discovery_limit_exceeded")
                        page = await client.list_tools(cursor=cursor)
                        page_tools = getattr(page, "tools", None)
                        if not isinstance(page_tools, (list, tuple)):
                            raise MCPClientError("discovery_invalid")

                        for raw_tool in page_tools:
                            tool = _normalize_discovered_tool(raw_tool)
                            if tool.name in discovered_names:
                                raise MCPClientError("discovery_invalid")
                            discovered_names.add(tool.name)
                            discovered.append(tool)
                            if len(discovered) > MAX_MCP_TOOL_COUNT:
                                raise MCPClientError("discovery_limit_exceeded")

                        next_cursor = getattr(page, "next_cursor", None)
                        if next_cursor is None:
                            return tuple(discovered)
                        if not isinstance(next_cursor, str) or not next_cursor:
                            raise MCPClientError("discovery_invalid")
                        if next_cursor in seen_cursors:
                            raise MCPClientError("discovery_cursor_cycle")
                        seen_cursors.add(next_cursor)
                        cursor = next_cursor
        except MCPClientError:
            raise
        except TimeoutError:
            raise MCPClientError("request_timeout") from None
        except Exception:
            raise MCPClientError("discovery_failed") from None

    async def call_tool(
        self,
        profile: MCPServerProfile,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Call an MCP tool and return bounded, explicitly untrusted data."""
        normalized_name = _normalize_call_tool_name(tool_name)
        normalized_arguments = _normalize_call_arguments(arguments)

        try:
            async with asyncio.timeout(profile.timeout_seconds):
                async with self.connect(profile) as client:
                    result = await client.call_tool(normalized_name, normalized_arguments)
                normalized_result = _normalize_tool_result(
                    profile=profile,
                    tool_name=normalized_name,
                    result=result,
                )
                encoded = _canonical_json_bytes(normalized_result)
                if len(encoded) > profile.max_output_bytes:
                    raise MCPClientError("output_too_large")
                return normalized_result
        except MCPClientError:
            raise
        except TimeoutError:
            raise MCPClientError("request_timeout") from None
        except Exception:
            raise MCPClientError("tool_call_failed") from None

    def _resolve_secret(self, profile: MCPServerProfile) -> str | None:
        if not profile.secret_ref:
            return None
        try:
            resolved = self._secret_store.get(profile.secret_ref)
        except SecretStoreError:
            raise MCPClientError("secret_unavailable") from None
        except Exception:
            raise MCPClientError("secret_unavailable") from None
        if resolved is None:
            raise MCPClientError("secret_not_configured")
        value = getattr(resolved, "value", None)
        if not isinstance(value, str) or not value:
            raise MCPClientError("secret_unavailable")
        return value

    @asynccontextmanager
    async def _connect_streamable_http(
        self,
        profile: MCPServerProfile,
        secret: str | None,
        *,
        maintenance: bool,
    ) -> AsyncIterator[MCPClientProtocol]:
        try:
            validator = (
                self._validate_maintenance_http_url
                if maintenance
                else self._validate_runtime_http_url
            )
            url = await asyncio.to_thread(validator, profile.url)
        except ValueError:
            raise MCPClientError("http_url_rejected") from None
        except Exception:
            raise MCPClientError("http_url_rejected") from None

        headers = {"Authorization": f"Bearer {secret}"} if secret else None
        require_private = bool(
            maintenance and self._maintenance_policy.http_scope == "private"
        )
        allow_private = (
            require_private
            or (not maintenance and self._allow_private_network)
        )
        try:
            async with httpx2.AsyncClient(
                headers=headers,
                timeout=httpx2.Timeout(profile.timeout_seconds),
                follow_redirects=False,
                trust_env=False,
                transport=_PinnedAsyncHTTPTransport(
                    allow_private=allow_private,
                    require_private=require_private,
                    max_response_bytes=MAX_MCP_WIRE_RESPONSE_BYTES,
                ),
            ) as http_client:
                async with streamable_http_client(
                    url,
                    http_client=http_client,
                    terminate_on_close=True,
                ) as transport:
                    async with Client(
                        transport,
                        raise_exceptions=False,
                        read_timeout_seconds=profile.timeout_seconds,
                    ) as client:
                        yield client
        except MCPClientError:
            raise
        except TimeoutError:
            raise MCPClientError("request_timeout") from None
        except Exception:
            raise MCPClientError("connection_failed") from None

    @asynccontextmanager
    async def _connect_stdio(
        self,
        profile: MCPServerProfile,
        secret: str | None,
    ) -> AsyncIterator[MCPClientProtocol]:
        command = await asyncio.to_thread(
            self._validated_stdio_command,
            profile.command,
        )
        cwd = await asyncio.to_thread(self._validated_stdio_cwd, profile.cwd)
        environment = dict(get_default_environment())
        if secret is not None:
            if not profile.secret_env_name:
                raise MCPClientError("secret_configuration_invalid")
            environment[profile.secret_env_name] = secret

        parameters = StdioServerParameters(
            command=sys.executable,
            args=[
                str(Path(__file__).with_name("stdio_guard.py")),
                str(MAX_MCP_WIRE_RESPONSE_BYTES),
                "--",
                str(command),
                *profile.args,
            ],
            env=environment,
            cwd=cwd,
        )
        try:
            async with stdio_client(parameters) as transport:
                async with Client(
                    transport,
                    raise_exceptions=False,
                    read_timeout_seconds=profile.timeout_seconds,
                ) as client:
                    yield client
        except MCPClientError:
            raise
        except TimeoutError:
            raise MCPClientError("request_timeout") from None
        except Exception:
            raise MCPClientError("connection_failed") from None

    def _validated_stdio_command(self, raw_command: str) -> Path:
        try:
            command = Path(raw_command)
            if not command.is_absolute():
                raise ValueError
            command = command.resolve(strict=True)
            if (
                command not in self._allowed_stdio_commands
                or not command.is_file()
                or not os.access(command, os.X_OK)
            ):
                raise ValueError
        except (OSError, ValueError):
            raise MCPClientError("stdio_command_rejected") from None
        return command

    def _validated_stdio_cwd(self, raw_cwd: str) -> Path:
        try:
            workspace = self._stdio_workspace.resolve(strict=True)
            if not workspace.is_dir():
                raise ValueError
            cwd = Path(raw_cwd).resolve(strict=True) if raw_cwd else workspace
            if not cwd.is_dir() or not cwd.is_relative_to(workspace):
                raise ValueError
        except (OSError, ValueError):
            raise MCPClientError("stdio_cwd_rejected") from None
        return cwd

    def _validate_runtime_http_url(self, raw_url: str) -> str:
        return validate_http_url(
            raw_url,
            field_name="MCP server URL",
            allow_private=self._allow_private_network,
        )

    def _validate_maintenance_http_url(self, raw_url: str) -> str:
        if self._maintenance_policy.http_scope == "public":
            return validate_http_url(
                raw_url,
                field_name="MCP server URL",
                allow_private=False,
            )
        return validate_http_url(
            raw_url,
            field_name="MCP server URL",
            allow_private=True,
            require_private=True,
        )


def _resolve_allowed_command(value: Path) -> Path:
    command = Path(value)
    if not command.is_absolute():
        raise ValueError("allowed_stdio_commands must contain absolute paths")
    return command.resolve(strict=False)


class _PinnedAsyncHTTPTransport(httpx2.AsyncHTTPTransport):
    """Resolve and validate the destination again at the actual TCP connect."""

    def __init__(
        self,
        *,
        allow_private: bool,
        require_private: bool = False,
        max_response_bytes: int,
    ) -> None:
        super().__init__(trust_env=False, retries=0)
        self._max_response_bytes = max(int(max_response_bytes), 1)
        ssl_context = self._pool._ssl_context
        self._pool = httpcore2.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=20,
            max_keepalive_connections=10,
            keepalive_expiry=5.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedNetworkBackend(
                allow_private=allow_private,
                require_private=require_private,
            ),
        )

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        raw_content_length = response.headers.get("content-length", "").strip()
        try:
            content_length = int(raw_content_length) if raw_content_length else None
        except ValueError:
            content_length = None
        if content_length is not None and content_length > self._max_response_bytes:
            await response.aclose()
            raise httpx2.StreamError("MCP response exceeded the wire limit")
        response.stream = _BoundedAsyncByteStream(
            response.stream,
            max_bytes=self._max_response_bytes,
        )
        return response


class _BoundedAsyncByteStream(httpx2.AsyncByteStream):
    def __init__(self, stream, *, max_bytes: int) -> None:
        self._stream = stream
        self._max_bytes = max(int(max_bytes), 1)

    async def __aiter__(self):
        received = 0
        async for chunk in self._stream:
            received += len(chunk)
            if received > self._max_bytes:
                await self._stream.aclose()
                raise httpx2.StreamError("MCP response exceeded the wire limit")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class _PinnedNetworkBackend(httpcore2.AsyncNetworkBackend):
    def __init__(
        self,
        *,
        allow_private: bool,
        require_private: bool = False,
    ) -> None:
        self._allow_private = allow_private
        self._require_private = require_private
        self._backend = httpcore2.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        try:
            addresses = await asyncio.to_thread(
                socket.getaddrinfo,
                host,
                port,
                0,
                socket.SOCK_STREAM,
            )
        except OSError:
            raise OSError("MCP server address could not be resolved") from None

        candidates: list[str] = []
        for item in addresses:
            sockaddr = item[4]
            if not sockaddr:
                raise OSError("MCP server address is invalid")
            candidate = str(sockaddr[0]).split("%", 1)[0]
            try:
                address = ipaddress.ip_address(candidate)
            except ValueError:
                raise OSError("MCP server address is invalid") from None
            if self._require_private and not is_trusted_private_address(address):
                raise OSError("MCP server address is not allowed")
            if not self._allow_private and not _is_allowed_public_address(address):
                raise OSError("MCP server address is not allowed")
            if candidate not in candidates:
                candidates.append(candidate)

        if not candidates:
            raise OSError("MCP server address could not be resolved")
        last_error: BaseException | None = None
        for candidate in candidates:
            try:
                return await self._backend.connect_tcp(
                    candidate,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except BaseException as exc:
                last_error = exc
        assert last_error is not None
        raise last_error

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options=None,
    ):
        raise OSError("Unix sockets are not supported for MCP HTTP profiles")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


def _is_allowed_public_address(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    if not address.is_global:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return True
    if address in _NAT64_LOCAL_USE_PREFIX:
        return False

    embedded: list[ipaddress.IPv4Address] = []
    if address.ipv4_mapped is not None:
        embedded.append(address.ipv4_mapped)
    if address.sixtofour is not None:
        embedded.append(address.sixtofour)
    if address.teredo is not None:
        embedded.extend(address.teredo)
    if address in _NAT64_WELL_KNOWN_PREFIX:
        embedded.append(ipaddress.IPv4Address(int(address) & 0xFFFFFFFF))
    return all(item.is_global for item in embedded)


def _normalize_discovered_tool(raw_tool: object) -> MCPDiscoveredTool:
    try:
        name = getattr(raw_tool, "name")
        description = getattr(raw_tool, "description", "") or ""
        input_schema = getattr(raw_tool, "input_schema")
        return MCPDiscoveredTool.from_dict(
            {
                "name": name,
                "description": description,
                "input_schema": input_schema,
            }
        )
    except (AttributeError, MCPProfileValidationError, TypeError, ValueError):
        raise MCPClientError("discovery_invalid") from None


def _normalize_call_tool_name(value: object) -> str:
    try:
        return normalize_mcp_tool_name(value)
    except MCPProfileValidationError:
        raise MCPClientError("tool_name_invalid") from None


def _normalize_call_arguments(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or not _is_json_value(value):
        raise MCPClientError("tool_arguments_invalid")
    try:
        canonical = _canonical_json_bytes(value)
        if len(canonical) > MAX_MCP_CALL_ARGUMENT_BYTES:
            raise MCPClientError("tool_arguments_invalid")
        normalized = json.loads(canonical)
    except MCPClientError:
        raise
    except (RecursionError, TypeError, ValueError, UnicodeEncodeError):
        raise MCPClientError("tool_arguments_invalid") from None
    if not isinstance(normalized, dict):
        raise MCPClientError("tool_arguments_invalid")
    return normalized


def _normalize_tool_result(
    *,
    profile: MCPServerProfile,
    tool_name: str,
    result: object,
) -> dict[str, Any]:
    raw_content = getattr(result, "content", None)
    if not isinstance(raw_content, (list, tuple)):
        raise MCPClientError("tool_result_invalid")

    content: list[str] = []
    content_bytes = 0
    for block in raw_content:
        if getattr(block, "type", None) != "text":
            raise MCPClientError("tool_result_unsupported_content")
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            raise MCPClientError("tool_result_invalid")
        try:
            content_bytes += len(text.encode("utf-8", errors="strict"))
        except UnicodeEncodeError:
            raise MCPClientError("tool_result_invalid") from None
        if content_bytes > profile.max_output_bytes:
            raise MCPClientError("output_too_large")
        content.append(text)

    structured_content = getattr(result, "structured_content", None)
    if structured_content is not None and not _is_json_value(structured_content):
        raise MCPClientError("tool_result_invalid")
    normalized = {
        "source": "mcp",
        "server_id": profile.profile_id,
        "tool_name": tool_name,
        "untrusted": True,
        "is_error": bool(getattr(result, "is_error", False)),
        "content": content,
        "structured_content": structured_content,
    }
    try:
        _canonical_json_bytes(normalized)
    except (TypeError, ValueError, UnicodeEncodeError):
        raise MCPClientError("tool_result_invalid") from None
    return normalized


def _canonical_json_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8", errors="strict")


def _is_json_value(value: object) -> bool:
    pending: list[tuple[object, int]] = [(value, 0)]
    node_count = 0
    while pending:
        item, depth = pending.pop()
        node_count += 1
        if node_count > MAX_MCP_JSON_NODES or depth > MAX_MCP_JSON_DEPTH:
            return False
        if item is None or isinstance(item, (bool, str, int)):
            continue
        if isinstance(item, float):
            if item != item or item in {float("inf"), float("-inf")}:
                return False
            continue
        if isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
            continue
        if isinstance(item, dict):
            if not all(isinstance(key, str) for key in item):
                return False
            pending.extend((child, depth + 1) for child in item.values())
            continue
        return False
    return True


__all__ = [
    "MCPClientError",
    "MCPClientFactoryProtocol",
    "MCPClientProtocol",
    "OfficialMCPClientFactory",
]
