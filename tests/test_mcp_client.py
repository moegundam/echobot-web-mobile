from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from echobot.mcp.client import (
    MCPClientError,
    OfficialMCPClientFactory,
    _BoundedAsyncByteStream,
    _PinnedNetworkBackend,
    httpx2,
)
from echobot.mcp.maintenance_policy import MCPMaintenancePolicy
from echobot.mcp.models import MCPServerProfile
from echobot.secrets import SecretMetadata, SecretStoreError, SecretValue


class _SecretStore:
    def __init__(self, values: dict[str, str] | None = None, *, error: Exception | None = None) -> None:
        self.values = values or {}
        self.error = error

    def get(self, name: str) -> SecretValue | None:
        if self.error is not None:
            raise self.error
        value = self.values.get(name)
        if value is None:
            return None
        return SecretValue(value=value, metadata=SecretMetadata(configured=True))

    def metadata(self, name: str) -> SecretMetadata:
        return SecretMetadata(configured=name in self.values)


class _FakeClient:
    def __init__(self, *, pages: list[object] | None = None, result: object | None = None) -> None:
        self.pages = list(pages or [])
        self.result = result
        self.list_cursors: list[str | None] = []
        self.calls: list[tuple[str, dict[str, object] | None]] = []

    async def list_tools(self, *, cursor: str | None = None) -> object:
        self.list_cursors.append(cursor)
        return self.pages.pop(0)

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
    ) -> object:
        self.calls.append((name, arguments))
        return self.result


class _SleepingClient(_FakeClient):
    async def list_tools(self, *, cursor: str | None = None) -> object:
        await asyncio.sleep(1)
        return SimpleNamespace(tools=[], next_cursor=None)


class _FakeTransportFactory(OfficialMCPClientFactory):
    def __init__(self, fake_client: _FakeClient) -> None:
        super().__init__(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=True),
        )
        self.fake_client = fake_client

    @asynccontextmanager
    async def connect(
        self,
        profile: MCPServerProfile,
        *,
        maintenance: bool = False,
    ):
        del maintenance
        yield self.fake_client


class _FakeSDKClient:
    def __init__(self, transport: object, **kwargs: object) -> None:
        self.transport = transport
        self.kwargs = kwargs

    async def __aenter__(self) -> _FakeClient:
        return _FakeClient()

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        return None


@asynccontextmanager
async def _fake_transport(*args: object, **kwargs: object):
    yield (object(), object())


class _ByteStream(httpx2.AsyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class MCPClientTests(unittest.IsolatedAsyncioTestCase):
    def _profile(self, **overrides: object) -> MCPServerProfile:
        data: dict[str, object] = {
            "profile_id": "weather-mcp",
            "name": "Weather MCP",
            "transport": "streamable_http",
            "enabled": True,
            "url": "https://public.example/mcp",
            "command": "",
            "args": [],
            "cwd": "",
            "secret_ref": "",
            "secret_env_name": "",
            "timeout_seconds": 1,
            "max_output_bytes": 1024,
            "allowed_tools": [],
            "discovered_tools": [],
            "revision": 1,
        }
        data.update(overrides)
        return MCPServerProfile.from_dict(data)

    async def test_disabled_profile_fails_closed(self) -> None:
        factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
        )

        with self.assertRaises(MCPClientError) as raised:
            async with factory.connect(self._profile(enabled=False)):
                pass

        self.assertEqual("profile_disabled", raised.exception.code)

    async def test_missing_and_invalid_secret_are_sanitized(self) -> None:
        missing_factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
        )
        profile = self._profile(secret_ref="MCP_TOKEN")
        with self.assertRaises(MCPClientError) as missing:
            async with missing_factory.connect(profile):
                pass
        self.assertEqual("secret_not_configured", missing.exception.code)

        secret = "super-secret-value"
        invalid_factory = OfficialMCPClientFactory(
            _SecretStore(error=SecretStoreError(f"bad {secret} https://private.example")),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
        )
        with self.assertRaises(MCPClientError) as invalid:
            async with invalid_factory.connect(profile):
                pass
        self.assertEqual("secret_unavailable", invalid.exception.code)
        self.assertNotIn(secret, str(invalid.exception))
        self.assertNotIn(secret, repr(invalid.exception))
        self.assertNotIn("private.example", str(invalid.exception))

    async def test_http_policy_and_transport_options_are_enforced(self) -> None:
        factory = OfficialMCPClientFactory(
            _SecretStore({"MCP_TOKEN": "secret-value"}),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=True, http_scope="public"),
        )
        profile = self._profile(secret_ref="MCP_TOKEN")
        with patch(
            "echobot.mcp.client.validate_http_url",
            side_effect=ValueError("http://127.0.0.1/private"),
        ):
            with self.assertRaises(MCPClientError) as rejected:
                async with factory.connect(profile):
                    pass
        self.assertEqual("http_url_rejected", rejected.exception.code)
        self.assertNotIn("127.0.0.1", str(rejected.exception))

        recorded: dict[str, object] = {}

        class _FakeHttpClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, traceback):
                return None

        def make_http_client(**kwargs: object) -> _FakeHttpClient:
            recorded["http"] = kwargs
            return _FakeHttpClient()

        @asynccontextmanager
        async def streamable(url: str, **kwargs: object):
            recorded["url"] = url
            recorded["stream"] = kwargs
            yield (object(), object())

        with (
            patch("echobot.mcp.client.httpx2.AsyncClient", side_effect=make_http_client),
            patch("echobot.mcp.client.streamable_http_client", streamable),
            patch("echobot.mcp.client.Client", _FakeSDKClient),
            patch("echobot.mcp.client.validate_http_url", return_value=profile.url),
        ):
            async with factory.connect(profile):
                pass

        http_options = recorded["http"]
        assert isinstance(http_options, dict)
        self.assertFalse(http_options["follow_redirects"])
        self.assertFalse(http_options["trust_env"])
        self.assertEqual({"Authorization": "Bearer secret-value"}, http_options["headers"])
        stream_options = recorded["stream"]
        assert isinstance(stream_options, dict)
        self.assertTrue(stream_options["terminate_on_close"])

        leaked_value = "https://server.example/raw-output-secret"

        @asynccontextmanager
        async def failing_streamable(url: str, **kwargs: object):
            raise RuntimeError(leaked_value)
            yield (object(), object())

        with (
            patch("echobot.mcp.client.streamable_http_client", failing_streamable),
            patch("echobot.mcp.client.validate_http_url", return_value=profile.url),
        ):
            with self.assertRaises(MCPClientError) as failed:
                async with factory.connect(profile):
                    pass
        self.assertEqual("connection_failed", failed.exception.code)
        self.assertNotIn(leaked_value, str(failed.exception))
        self.assertNotIn(leaked_value, repr(failed.exception))

    async def test_maintenance_policy_blocks_disabled_or_wrong_network_scope(self) -> None:
        disabled_factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=False),
        )
        with self.assertRaises(MCPClientError) as disabled:
            disabled_factory.check_maintenance_access(self._profile())
        self.assertEqual("maintenance_disabled", disabled.exception.code)

        private_factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=True, http_scope="private"),
        )
        with self.assertRaises(MCPClientError) as public_target:
            private_factory.check_maintenance_access(self._profile(url="https://public.example/mcp"))
        self.assertEqual("http_url_rejected", public_target.exception.code)

        public_factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=True, http_scope="public"),
        )
        with self.assertRaises(MCPClientError) as private_target:
            public_factory.check_maintenance_access(self._profile(url="http://127.0.0.1:8765/mcp"))
        self.assertEqual("http_url_rejected", private_target.exception.code)
        self.assertNotIn("127.0.0.1", str(private_target.exception))

    async def test_maintenance_policy_allows_private_http_only_when_configured(self) -> None:
        factory = OfficialMCPClientFactory(
            _SecretStore(),
            allow_private_network=False,
            stdio_workspace=Path.cwd(),
            allowed_stdio_commands=[],
            maintenance_policy=MCPMaintenancePolicy(enabled=True, http_scope="private"),
        )
        factory.check_maintenance_access(self._profile(url="http://127.0.0.1:8765/mcp"))

    async def test_http_wire_stream_stops_before_oversized_body_is_buffered(self) -> None:
        inner = _ByteStream([b"1234", b"5678"])
        stream = _BoundedAsyncByteStream(inner, max_bytes=6)

        received = []
        with self.assertRaises(httpx2.StreamError):
            async for chunk in stream:
                received.append(chunk)

        self.assertEqual(received, [b"1234"])
        self.assertTrue(inner.closed)

    async def test_pinned_backend_rejects_nat64_private_ipv4_target(self) -> None:
        backend = _PinnedNetworkBackend(allow_private=False)
        backend._backend = AsyncMock()
        address = "64:ff9b::a9fe:a9fe"

        with patch(
            "echobot.mcp.client.socket.getaddrinfo",
            return_value=[
                (
                    10,
                    1,
                    6,
                    "",
                    (address, 443, 0, 0),
                )
            ],
        ):
            with self.assertRaises(OSError):
                await backend.connect_tcp("public.example", 443)

        backend._backend.connect_tcp.assert_not_awaited()

    async def test_private_maintenance_backend_rejects_public_dns_answer(self) -> None:
        backend = _PinnedNetworkBackend(
            allow_private=True,
            require_private=True,
        )
        backend._backend = AsyncMock()
        with patch(
            "echobot.mcp.client.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("8.8.8.8", 8765))],
        ):
            with self.assertRaises(OSError):
                await backend.connect_tcp("mcp.internal", 8765)

        backend._backend.connect_tcp.assert_not_awaited()

    async def test_private_maintenance_backend_connects_to_private_dns_answer(
        self,
    ) -> None:
        backend = _PinnedNetworkBackend(
            allow_private=True,
            require_private=True,
        )
        backend._backend = AsyncMock()
        backend._backend.connect_tcp.return_value = object()
        with patch(
            "echobot.mcp.client.socket.getaddrinfo",
            return_value=[(2, 1, 6, "", ("10.0.0.5", 8765))],
        ):
            await backend.connect_tcp("mcp.internal", 8765)

        backend._backend.connect_tcp.assert_awaited_once()

    async def test_stdio_requires_allowed_executable_and_workspace_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            workspace.mkdir()
            command = workspace / "server"
            command.write_text("#!/bin/sh\n", encoding="utf-8")
            command.chmod(0o700)
            factory = OfficialMCPClientFactory(
                _SecretStore({"MCP_TOKEN": "secret-value"}),
                allow_private_network=False,
                stdio_workspace=workspace,
                allowed_stdio_commands=[command],
                maintenance_policy=MCPMaintenancePolicy(
                    enabled=True,
                    stdio_enabled=True,
                ),
            )
            profile = self._profile(
                transport="stdio",
                url="",
                command=str(command),
                cwd=str(workspace),
                secret_ref="MCP_TOKEN",
                secret_env_name="MCP_TOKEN",
            )
            captured: dict[str, object] = {}

            @asynccontextmanager
            async def stdio(parameters: object):
                captured["parameters"] = parameters
                yield (object(), object())

            with (
                patch("echobot.mcp.client.get_default_environment", return_value={"PATH": "/safe"}),
                patch("echobot.mcp.client.stdio_client", stdio),
                patch("echobot.mcp.client.Client", _FakeSDKClient),
            ):
                async with factory.connect(profile):
                    pass
            parameters = captured["parameters"]
            self.assertEqual(sys.executable, parameters.command)
            self.assertEqual(
                ["--", str(command.resolve())],
                parameters.args[2:4],
            )
            self.assertEqual(str(workspace.resolve()), str(parameters.cwd))
            self.assertEqual({"PATH": "/safe", "MCP_TOKEN": "secret-value"}, parameters.env)

            blocked = replace(profile, command=str(workspace / "not-allowed"))
            with self.assertRaises(MCPClientError) as command_error:
                async with factory.connect(blocked):
                    pass
            self.assertEqual("stdio_command_rejected", command_error.exception.code)

            outside = Path(temp_dir) / "outside"
            outside.mkdir()
            escaped_cwd = replace(profile, cwd=str(outside))
            with self.assertRaises(MCPClientError) as cwd_error:
                async with factory.connect(escaped_cwd):
                    pass
            self.assertEqual("stdio_cwd_rejected", cwd_error.exception.code)

    async def test_stdio_maintenance_requires_policy_and_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir) / "workspace"
            workspace.mkdir()
            command = workspace / "server"
            command.write_text("#!/bin/sh\n", encoding="utf-8")
            command.chmod(0o700)
            profile = self._profile(
                transport="stdio",
                url="",
                command=str(command),
                cwd=str(workspace),
            )

            disabled_stdio_factory = OfficialMCPClientFactory(
                _SecretStore(),
                allow_private_network=False,
                stdio_workspace=workspace,
                allowed_stdio_commands=[command],
                maintenance_policy=MCPMaintenancePolicy(
                    enabled=True,
                    stdio_enabled=False,
                ),
            )
            with self.assertRaises(MCPClientError) as disabled_stdio:
                disabled_stdio_factory.check_maintenance_access(profile)
            self.assertEqual("maintenance_disabled", disabled_stdio.exception.code)

            enabled_stdio_factory = OfficialMCPClientFactory(
                _SecretStore(),
                allow_private_network=False,
                stdio_workspace=workspace,
                allowed_stdio_commands=[command],
                maintenance_policy=MCPMaintenancePolicy(
                    enabled=True,
                    stdio_enabled=True,
                ),
            )
            enabled_stdio_factory.check_maintenance_access(profile)

            not_allowlisted = OfficialMCPClientFactory(
                _SecretStore(),
                allow_private_network=False,
                stdio_workspace=workspace,
                allowed_stdio_commands=[],
                maintenance_policy=MCPMaintenancePolicy(
                    enabled=True,
                    stdio_enabled=True,
                ),
            )
            with self.assertRaises(MCPClientError) as rejected:
                not_allowlisted.check_maintenance_access(profile)
            self.assertEqual("stdio_command_rejected", rejected.exception.code)

    async def test_stdio_guard_rejects_oversized_line_before_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            child = Path(temp_dir) / "oversized.py"
            child.write_text(
                "import sys\nsys.stdout.buffer.write(b'x' * 4096)\nsys.stdout.flush()\n",
                encoding="utf-8",
            )
            guard = Path(__file__).parents[1] / "echobot" / "mcp" / "stdio_guard.py"

            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(guard), "1024", "--", sys.executable, str(child)],
                input=b"",
                capture_output=True,
                timeout=5,
                check=False,
            )

        self.assertEqual(result.returncode, 3)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"MCP stdio wire limit exceeded", result.stderr)
        self.assertNotIn(b"xxxx", result.stderr)

    async def test_stdio_guard_preserves_bounded_protocol_lines(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            child = Path(temp_dir) / "echo.py"
            child.write_text(
                "import sys\nfor line in sys.stdin.buffer:\n"
                "    sys.stdout.buffer.write(line)\n    sys.stdout.buffer.flush()\n",
                encoding="utf-8",
            )
            guard = Path(__file__).parents[1] / "echobot" / "mcp" / "stdio_guard.py"
            message = b'{"jsonrpc":"2.0","id":1,"result":{}}\n'

            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(guard), "1024", "--", sys.executable, str(child)],
                input=message,
                capture_output=True,
                timeout=5,
                check=False,
            )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, message)
        self.assertEqual(result.stderr, b"")

    async def test_stdio_guard_never_forwards_server_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            child = Path(temp_dir) / "stderr.py"
            canary = "mcp-secret-canary"
            child.write_text(
                "import os, sys\n"
                "sys.stderr.write(os.environ['MCP_TOKEN'])\n"
                "sys.stderr.flush()\n",
                encoding="utf-8",
            )
            guard = Path(__file__).parents[1] / "echobot" / "mcp" / "stdio_guard.py"
            environment = dict(os.environ)
            environment["MCP_TOKEN"] = canary

            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, str(guard), "1024", "--", sys.executable, str(child)],
                input=b"",
                capture_output=True,
                env=environment,
                timeout=5,
                check=False,
            )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")
        self.assertNotIn(canary.encode(), result.stderr)

    async def test_list_tools_rejects_cursor_cycle_and_schema_errors(self) -> None:
        cycle_client = _FakeClient(
            pages=[
                SimpleNamespace(tools=[], next_cursor="again"),
                SimpleNamespace(tools=[], next_cursor="again"),
            ]
        )
        with self.assertRaises(MCPClientError) as cycle:
            await _FakeTransportFactory(cycle_client).list_tools(self._profile())
        self.assertEqual("discovery_cursor_cycle", cycle.exception.code)

        invalid_client = _FakeClient(
            pages=[
                SimpleNamespace(
                    tools=[SimpleNamespace(name="bad", description="", input_schema={"type": "array"})],
                    next_cursor=None,
                )
            ]
        )
        with self.assertRaises(MCPClientError) as invalid:
            await _FakeTransportFactory(invalid_client).list_tools(self._profile())
        self.assertEqual("discovery_invalid", invalid.exception.code)

    async def test_list_tools_limits_and_times_out(self) -> None:
        too_many = [
            SimpleNamespace(name=f"tool-{index}", description="", input_schema={"type": "object"})
            for index in range(101)
        ]
        with self.assertRaises(MCPClientError) as limit:
            await _FakeTransportFactory(
                _FakeClient(pages=[SimpleNamespace(tools=too_many, next_cursor=None)])
            ).list_tools(self._profile())
        self.assertEqual("discovery_limit_exceeded", limit.exception.code)

        timeout_profile = replace(self._profile(), timeout_seconds=0.01)
        with self.assertRaises(MCPClientError) as timeout:
            await _FakeTransportFactory(_SleepingClient()).list_tools(timeout_profile)
        self.assertEqual("request_timeout", timeout.exception.code)

    async def test_call_tool_normalizes_untrusted_text_and_structured_output(self) -> None:
        client = _FakeClient(
            result=SimpleNamespace(
                content=[SimpleNamespace(type="text", text="weather is clear")],
                structured_content={"temperature": 25},
                is_error=False,
            )
        )

        result = await _FakeTransportFactory(client).call_tool(
            self._profile(),
            "get-weather",
            {"city": "Taipei"},
        )

        self.assertEqual(
            {
                "source": "mcp",
                "server_id": "weather-mcp",
                "tool_name": "get-weather",
                "untrusted": True,
                "is_error": False,
                "content": ["weather is clear"],
                "structured_content": {"temperature": 25},
            },
            result,
        )
        self.assertEqual([("get-weather", {"city": "Taipei"})], client.calls)

    async def test_call_tool_rejects_unsupported_content_and_large_output(self) -> None:
        image_client = _FakeClient(
            result=SimpleNamespace(
                content=[SimpleNamespace(type="image", data="base64")],
                structured_content=None,
                is_error=False,
            )
        )
        with self.assertRaises(MCPClientError) as unsupported:
            await _FakeTransportFactory(image_client).call_tool(
                self._profile(), "image-tool", {}
            )
        self.assertEqual("tool_result_unsupported_content", unsupported.exception.code)

        large_client = _FakeClient(
            result=SimpleNamespace(
                content=[SimpleNamespace(type="text", text="x" * 2048)],
                structured_content=None,
                is_error=False,
            )
        )
        with self.assertRaises(MCPClientError) as too_large:
            await _FakeTransportFactory(large_client).call_tool(
                self._profile(), "large-tool", {}
            )
        self.assertEqual("output_too_large", too_large.exception.code)

    async def test_call_tool_rejects_invalid_name_and_non_json_arguments(self) -> None:
        factory = _FakeTransportFactory(_FakeClient())
        with self.assertRaises(MCPClientError) as bad_name:
            await factory.call_tool(self._profile(), "bad tool", {})
        self.assertEqual("tool_name_invalid", bad_name.exception.code)
        with self.assertRaises(MCPClientError) as bad_arguments:
            await factory.call_tool(self._profile(), "valid-name", {"value": object()})
        self.assertEqual("tool_arguments_invalid", bad_arguments.exception.code)

        with self.assertRaises(MCPClientError) as oversized_arguments:
            await factory.call_tool(
                self._profile(),
                "valid-name",
                {"value": "x" * (64 * 1024)},
            )
        self.assertEqual("tool_arguments_invalid", oversized_arguments.exception.code)

        deeply_nested: dict[str, object] = {}
        cursor = deeply_nested
        for _ in range(40):
            child: dict[str, object] = {}
            cursor["value"] = child
            cursor = child
        with self.assertRaises(MCPClientError) as deep_arguments:
            await factory.call_tool(self._profile(), "valid-name", deeply_nested)
        self.assertEqual("tool_arguments_invalid", deep_arguments.exception.code)

    def test_error_representation_only_contains_stable_code(self) -> None:
        error = MCPClientError("tool_call_failed")

        self.assertEqual("MCP client error: tool_call_failed", str(error))
        self.assertEqual("MCPClientError(code='tool_call_failed')", repr(error))
        self.assertNotIn("https", repr(error))
        self.assertNotIn("secret", repr(error))
        with self.assertRaises(ValueError):
            MCPClientError("https://secret.example/arguments")


if __name__ == "__main__":
    unittest.main()
