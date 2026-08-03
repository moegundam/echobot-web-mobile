from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from echobot.mcp import MCPMaintenancePolicy
from echobot.mcp import MCPProfileRepository
from echobot.runtime.bootstrap import RuntimeOptions, build_runtime_context
from echobot.secrets import CompositeSecretStore


class MCPRuntimeWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_uses_composite_secret_resolver(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {}, clear=True):
                context = build_runtime_context(
                    RuntimeOptions(
                        workspace=Path(temp_dir),
                        allow_unconfigured_llm=True,
                        no_memory=True,
                        no_skills=True,
                        no_heartbeat=True,
                    ),
                    load_session_state=False,
                )
            try:
                manager = context.mcp_manager
                self.assertIsNotNone(manager)
                secret_store = getattr(manager, "_secret_store")
                self.assertIsInstance(secret_store, CompositeSecretStore)
            finally:
                await context.close_runtime_stores()

    async def test_runtime_registry_includes_only_enabled_allowlisted_mcp_tools(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(os.environ, {}, clear=True):
                context = build_runtime_context(
                    RuntimeOptions(
                        workspace=workspace,
                        allow_unconfigured_llm=True,
                        no_memory=True,
                        no_skills=True,
                        no_heartbeat=True,
                    ),
                    load_session_state=False,
                )
            try:
                repository = MCPProfileRepository(
                    workspace / ".echobot" / "mcp" / "servers.json"
                )
                profile = repository.create(
                    {
                        "name": "Runtime MCP",
                        "transport": "streamable_http",
                        "url": "https://mcp.example.test/mcp",
                        "enabled": True,
                    }
                )
                discovered = repository.replace_discovered_tools(
                    profile.profile_id,
                    [
                        {
                            "name": "lookup",
                            "description": "remote prose",
                            "input_schema": {"type": "object"},
                        }
                    ],
                )
                registry_without_allowlist = context.tool_registry_factory("demo", False)
                assert registry_without_allowlist is not None
                self.assertFalse(
                    any(name.startswith("mcp__") for name in registry_without_allowlist.names())
                )

                repository.update(
                    profile.profile_id,
                    {
                        "allowed_tools": [
                            {
                                "name": "lookup",
                                "risk": "external",
                                "permissions": [],
                            }
                        ]
                    },
                    expected_revision=discovered.revision,
                )
                registry = context.tool_registry_factory("demo", False)
                assert registry is not None
                mcp_names = [name for name in registry.names() if name.startswith("mcp__")]
                self.assertEqual(
                    mcp_names,
                    [f"mcp__{profile.profile_id}__lookup"],
                )

                repository.update(
                    profile.profile_id,
                    {"enabled": False},
                )
                disabled_registry = context.tool_registry_factory("demo", False)
                assert disabled_registry is not None
                self.assertFalse(
                    any(name.startswith("mcp__") for name in disabled_registry.names())
                )
            finally:
                await context.close_runtime_stores()

    async def test_no_tools_option_disables_mcp_adapters_too(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(os.environ, {}, clear=True):
                context = build_runtime_context(
                    RuntimeOptions(
                        workspace=Path(temp_dir),
                        allow_unconfigured_llm=True,
                        no_memory=True,
                        no_skills=True,
                        no_heartbeat=True,
                        no_tools=True,
                    ),
                    load_session_state=False,
                )
            try:
                self.assertIsNotNone(context.mcp_manager)
                self.assertIsNone(context.tool_registry_factory("demo", False))
            finally:
                await context.close_runtime_stores()

    async def test_runtime_uses_fail_closed_mcp_maintenance_env_defaults(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_MCP_MAINTENANCE_ENABLED": "maybe",
                    "ECHOBOT_MCP_MAINTENANCE_HTTP_SCOPE": "internet",
                    "ECHOBOT_MCP_MAINTENANCE_STDIO_ENABLED": "sometimes",
                },
                clear=True,
            ):
                context = build_runtime_context(
                    RuntimeOptions(
                        workspace=Path(temp_dir),
                        allow_unconfigured_llm=True,
                        no_memory=True,
                        no_skills=True,
                        no_heartbeat=True,
                    ),
                    load_session_state=False,
                )
            try:
                manager = context.mcp_manager
                self.assertIsNotNone(manager)
                client_factory = getattr(manager, "_client_factory")
                policy = getattr(client_factory, "_maintenance_policy")
                self.assertEqual(
                    policy,
                    MCPMaintenancePolicy(
                        enabled=False,
                        http_scope="private",
                        stdio_enabled=False,
                    ),
                )
            finally:
                await context.close_runtime_stores()


if __name__ == "__main__":
    unittest.main()
