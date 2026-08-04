from __future__ import annotations

import unittest

from echobot.mcp.models import (
    MCPAllowedTool,
    MCPDiscoveredTool,
    MCPProfileValidationError,
    MCPServerProfile,
)
from echobot.tools import ToolPermission, ToolRisk


def profile_payload(**updates):
    payload = {
        "profile_id": "mcp_123456789abc",
        "name": "Reference tools",
        "transport": "streamable_http",
        "enabled": True,
        "url": "https://mcp.example.test/mcp",
        "command": "",
        "args": [],
        "cwd": "",
        "secret_ref": "ECHOBOT_MCP_REFERENCE_TOKEN",
        "secret_env_name": "",
        "timeout_seconds": 15,
        "max_output_bytes": 32768,
        "allowed_tools": [
            {
                "name": "lookup",
                "risk": "external",
                "permissions": ["network_public"],
            }
        ],
        "discovered_tools": [
            {
                "name": "lookup",
                "description": "Look up a record.",
                "input_schema": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}},
                    "required": ["id"],
                    "additionalProperties": False,
                },
            }
        ],
        "revision": 2,
        "created_at": "2026-08-03T00:00:00+00:00",
        "updated_at": "2026-08-03T00:00:01+00:00",
        "last_discovered_at": "2026-08-03T00:00:01+00:00",
    }
    payload.update(updates)
    return payload


class MCPModelTests(unittest.TestCase):
    def test_secret_ref_accepts_legacy_env_and_explicit_composite_sources(self):
        for secret_ref in (
            "ECHOBOT_MCP_REFERENCE_TOKEN",
            "env:ECHOBOT_MCP_REFERENCE_TOKEN",
            "keyring:mcp/reference-token",
        ):
            with self.subTest(secret_ref=secret_ref):
                profile = MCPServerProfile.from_dict(
                    profile_payload(secret_ref=secret_ref)
                )
                self.assertEqual(profile.secret_ref, secret_ref)

    def test_secret_ref_rejects_unknown_or_malformed_sources(self):
        for secret_ref in (
            "file:/tmp/token",
            "vault:mcp/token",
            "keyring:/missing",
            "env:NOT VALID",
        ):
            with self.subTest(secret_ref=secret_ref):
                with self.assertRaisesRegex(
                    MCPProfileValidationError,
                    "secret_ref",
                ):
                    MCPServerProfile.from_dict(
                        profile_payload(secret_ref=secret_ref)
                    )

    def test_enabled_must_be_a_real_boolean(self):
        for value in ("false", 0, 1, [], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    MCPProfileValidationError,
                    "enabled must be a boolean",
                ):
                    MCPServerProfile.from_dict(profile_payload(enabled=value))

    def test_public_profile_never_exposes_secret_ref(self):
        profile = MCPServerProfile.from_dict(profile_payload())

        public = profile.to_public_dict(secret_configured=True)

        self.assertNotIn("secret_ref", public)
        self.assertTrue(public["secret_configured"])
        self.assertEqual(profile.secret_ref, "ECHOBOT_MCP_REFERENCE_TOKEN")

    def test_allowed_tool_always_has_call_mcp_permission(self):
        allowed = MCPAllowedTool.from_dict(
            {"name": "lookup", "risk": "external", "permissions": []}
        )

        self.assertEqual(allowed.risk, ToolRisk.EXTERNAL)
        self.assertIn(ToolPermission.CALL_MCP, allowed.permissions)

    def test_read_or_write_risk_cannot_classify_mcp_tool(self):
        for risk in ("read", "write", "unclassified"):
            with self.subTest(risk=risk):
                with self.assertRaises(MCPProfileValidationError):
                    MCPAllowedTool.from_dict(
                        {"name": "lookup", "risk": risk, "permissions": []}
                    )

    def test_allowlist_must_reference_current_discovery(self):
        with self.assertRaisesRegex(
            MCPProfileValidationError,
            "undiscovered tools",
        ):
            MCPServerProfile.from_dict(
                profile_payload(
                    allowed_tools=[
                        {
                            "name": "delete_everything",
                            "risk": "system",
                            "permissions": [],
                        }
                    ]
                )
            )

    def test_stdio_requires_absolute_command_and_secret_env_name(self):
        with self.assertRaisesRegex(MCPProfileValidationError, "absolute path"):
            MCPServerProfile.from_dict(
                profile_payload(
                    transport="stdio",
                    url="",
                    command="python",
                    allowed_tools=[],
                    secret_env_name="MCP_TOKEN",
                )
            )

        with self.assertRaisesRegex(MCPProfileValidationError, "secret_env_name"):
            MCPServerProfile.from_dict(
                profile_payload(
                    transport="stdio",
                    url="",
                    command="/usr/bin/python3",
                    allowed_tools=[],
                    secret_env_name="",
                )
            )

    def test_stdio_arguments_reject_inline_secret_assignment(self):
        with self.assertRaisesRegex(MCPProfileValidationError, "secret_ref"):
            MCPServerProfile.from_dict(
                profile_payload(
                    transport="stdio",
                    url="",
                    command="/usr/bin/python3",
                    args=["--token=do-not-store-this"],
                    allowed_tools=[],
                    secret_ref="",
                )
            )

        for arguments in (
            ["--token", "plaintext-secret"],
            ["--api-key", "plaintext-secret"],
            ["--access-token", "plaintext-secret"],
            ["--client-secret", "plaintext-secret"],
            ["--oauth-token", "plaintext-secret"],
            ["--oauthToken", "plaintext-secret"],
            ["--header", "Authorization: Bearer plaintext-secret"],
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(MCPProfileValidationError, "secret_ref"):
                    MCPServerProfile.from_dict(
                        profile_payload(
                            transport="stdio",
                            url="",
                            command="/usr/bin/python3",
                            args=arguments,
                            allowed_tools=[],
                            secret_ref="",
                        )
                    )

    def test_http_bearer_secret_requires_https(self):
        with self.assertRaisesRegex(MCPProfileValidationError, "HTTPS"):
            MCPServerProfile.from_dict(
                profile_payload(url="http://public.example.test/mcp")
            )

    def test_stdio_tools_require_system_risk(self):
        with self.assertRaisesRegex(MCPProfileValidationError, "system risk"):
            MCPServerProfile.from_dict(
                profile_payload(
                    transport="stdio",
                    url="",
                    command="/usr/bin/python3",
                    secret_ref="",
                    secret_env_name="",
                )
            )

    def test_remote_schema_and_description_are_bounded(self):
        with self.assertRaisesRegex(MCPProfileValidationError, "description"):
            MCPDiscoveredTool.from_dict(
                {
                    "name": "lookup",
                    "description": "x" * 2049,
                    "input_schema": {"type": "object"},
                }
            )

        with self.assertRaisesRegex(MCPProfileValidationError, "references"):
            MCPDiscoveredTool.from_dict(
                {
                    "name": "lookup",
                    "description": "",
                    "input_schema": {
                        "type": "object",
                        "properties": {"value": {"$ref": "https://example.test/schema"}},
                    },
                }
            )

        with self.assertRaisesRegex(MCPProfileValidationError, "schema"):
            MCPDiscoveredTool.from_dict(
                {
                    "name": "lookup",
                    "description": "",
                    "input_schema": {
                        "type": "object",
                        "properties": {"value": {"enum": ["x" * (33 * 1024)]}},
                    },
                }
            )

    def test_duplicate_discovered_tool_names_fail_closed(self):
        duplicate = {
            "name": "lookup",
            "description": "",
            "input_schema": {"type": "object"},
        }
        with self.assertRaisesRegex(MCPProfileValidationError, "unique"):
            MCPServerProfile.from_dict(
                profile_payload(
                    allowed_tools=[],
                    discovered_tools=[duplicate, duplicate],
                )
            )


if __name__ == "__main__":
    unittest.main()
