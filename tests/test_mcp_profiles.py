from __future__ import annotations

import json
import stat
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from echobot.mcp.models import MCPProfileValidationError
from echobot.mcp.profiles import (
    MCPProfileConflictError,
    MCPProfileRepository,
)


def profile_payload(name: str = "Weather") -> dict[str, object]:
    return {
        "name": name,
        "transport": "streamable_http",
        "url": "https://mcp.example.test/tools",
        "timeout_seconds": 15,
        "max_output_bytes": 32768,
    }


def discovered_tool(name: str = "forecast") -> dict[str, object]:
    return {
        "name": name,
        "description": "Returns a forecast",
        "input_schema": {"type": "object", "properties": {}},
    }


class MCPProfileRepositoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "mcp-profiles.json"
        self.repository = MCPProfileRepository(self.path)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_create_list_get_and_secret_ref_do_not_store_plaintext_secret(self) -> None:
        profile = self.repository.create(
            {**profile_payload(), "secret_ref": "MCP_WEATHER_TOKEN"}
        )

        self.assertTrue(profile.profile_id.startswith("mcp_"))
        self.assertEqual(profile.revision, 1)
        self.assertEqual(self.repository.list_profiles(), [profile])
        self.assertEqual(self.repository.get(profile.profile_id), profile)
        with self.assertRaises(FrozenInstanceError):
            profile.enabled = True
        stored = self.path.read_text(encoding="utf-8")
        self.assertIn("MCP_WEATHER_TOKEN", stored)
        self.assertNotIn("plaintext-secret", stored)

    def test_atomic_write_uses_private_file_mode(self) -> None:
        self.repository.create(profile_payload())
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_existing_profile_file_with_broad_permissions_is_rejected(self) -> None:
        self.repository.create(profile_payload())
        self.path.chmod(0o644)

        with self.assertRaisesRegex(MCPProfileValidationError, "permissions"):
            self.repository.list_profiles()

    def test_crud_and_revision_conflicts(self) -> None:
        profile = self.repository.create(profile_payload())
        updated = self.repository.update(
            profile.profile_id,
            {"enabled": True},
            expected_revision=profile.revision,
        )
        self.assertTrue(updated.enabled)
        self.assertEqual(updated.revision, 2)
        with self.assertRaises(MCPProfileConflictError):
            self.repository.update(profile.profile_id, {"enabled": False}, expected_revision=1)
        with self.assertRaises(MCPProfileConflictError):
            self.repository.delete(profile.profile_id, expected_revision=1)
        self.repository.delete(profile.profile_id, expected_revision=updated.revision)
        with self.assertRaises(KeyError):
            self.repository.get(profile.profile_id)

    def test_duplicate_names_are_rejected(self) -> None:
        self.repository.create(profile_payload())
        with self.assertRaises(MCPProfileValidationError):
            self.repository.create(profile_payload())

    def test_malformed_oversized_and_symlink_files_are_rejected(self) -> None:
        self.path.write_text("not-json", encoding="utf-8")
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

        self.path.write_bytes(b"{" + b" " * (1024 * 1024) + b"}")
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

        target = Path(self.temp_dir.name) / "real.json"
        target.write_text('{"version": 1, "profiles": []}', encoding="utf-8")
        self.path.unlink()
        self.path.symlink_to(target)
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

    def test_allowlist_requires_discovery_and_endpoint_change_clears_discovery(self) -> None:
        profile = self.repository.create(profile_payload())
        with self.assertRaises(MCPProfileValidationError):
            self.repository.update(
                profile.profile_id,
                {
                    "allowed_tools": [
                        {
                            "name": "forecast",
                            "risk": "external",
                            "permissions": [],
                        }
                    ]
                },
            )

        discovered = self.repository.replace_discovered_tools(
            profile.profile_id, [discovered_tool()]
        )
        allowed = self.repository.update(
            profile.profile_id,
            {
                "allowed_tools": [
                    {"name": "forecast", "risk": "external", "permissions": []}
                ]
            },
            expected_revision=discovered.revision,
        )
        cleared = self.repository.update(
            profile.profile_id,
            {"url": "https://other.example.test/tools"},
            expected_revision=allowed.revision,
        )
        self.assertEqual(cleared.discovered_tools, ())
        self.assertEqual(cleared.allowed_tools, ())
        self.assertEqual(cleared.last_discovered_at, "")

    def test_secret_identity_change_clears_discovery_and_allowlist(self) -> None:
        profile = self.repository.create(
            {**profile_payload(), "secret_ref": "MCP_TENANT_A_TOKEN"}
        )
        discovered = self.repository.replace_discovered_tools(
            profile.profile_id,
            [discovered_tool()],
        )
        allowed = self.repository.update(
            profile.profile_id,
            {
                "allowed_tools": [
                    {"name": "forecast", "risk": "external", "permissions": []}
                ]
            },
            expected_revision=discovered.revision,
        )

        changed = self.repository.update(
            profile.profile_id,
            {"secret_ref": "MCP_TENANT_B_TOKEN"},
            expected_revision=allowed.revision,
        )

        self.assertEqual(changed.discovered_tools, ())
        self.assertEqual(changed.allowed_tools, ())
        self.assertEqual(changed.last_discovered_at, "")

    def test_transport_change_removes_irrelevant_endpoint_fields(self) -> None:
        profile = self.repository.create(profile_payload())

        changed = self.repository.update(
            profile.profile_id,
            {
                "transport": "stdio",
                "command": "/usr/bin/python3",
                "args": ["-m", "example_mcp"],
                "cwd": "/tmp",
            },
            expected_revision=profile.revision,
        )

        self.assertEqual(changed.url, "")
        self.assertEqual(changed.command, "/usr/bin/python3")

    def test_discovery_removes_stale_allowed_tools(self) -> None:
        profile = self.repository.create(profile_payload())
        discovered = self.repository.replace_discovered_tools(
            profile.profile_id,
            [discovered_tool("forecast"), discovered_tool("clock")],
        )
        allowed = self.repository.update(
            profile.profile_id,
            {
                "allowed_tools": [
                    {"name": "forecast", "risk": "external", "permissions": []},
                    {"name": "clock", "risk": "system", "permissions": []},
                ]
            },
            expected_revision=discovered.revision,
        )
        refreshed = self.repository.replace_discovered_tools(
            profile.profile_id,
            [discovered_tool("forecast")],
            expected_revision=allowed.revision,
        )
        self.assertEqual([tool.name for tool in refreshed.allowed_tools], ["forecast"])

    def test_atomic_write_failure_preserves_old_data(self) -> None:
        original = self.repository.create(profile_payload())
        with patch("echobot.mcp.profiles.atomic_write_text", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.repository.update(original.profile_id, {"enabled": True})
        self.assertEqual(self.repository.get(original.profile_id), original)

    def test_write_rejects_state_larger_than_read_limit(self) -> None:
        original = self.repository.create(profile_payload())
        huge_tools = [
            {
                "name": f"tool_{index}",
                "description": "x" * 2048,
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "value": {"enum": ["y" * 9000]},
                    },
                },
            }
            for index in range(100)
        ]

        with self.assertRaisesRegex(MCPProfileValidationError, "too large"):
            self.repository.replace_discovered_tools(original.profile_id, huge_tools)
        self.assertEqual(self.repository.get(original.profile_id), original)

    def test_duplicate_ids_in_existing_state_are_rejected(self) -> None:
        profile = self.repository.create(profile_payload())
        state = json.loads(self.path.read_text(encoding="utf-8"))
        state["profiles"].append(state["profiles"][0])
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

    def test_duplicate_names_in_existing_state_are_rejected(self) -> None:
        profile = self.repository.create(profile_payload())
        state = json.loads(self.path.read_text(encoding="utf-8"))
        duplicate = dict(state["profiles"][0])
        duplicate["profile_id"] = "mcp_0123456789ab"
        state["profiles"].append(duplicate)
        self.path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(MCPProfileValidationError):
            self.repository.list_profiles()

    def test_repository_is_thread_safe_for_simple_creates(self) -> None:
        from concurrent.futures import ThreadPoolExecutor

        def create(index: int) -> str:
            return self.repository.create(profile_payload(f"Profile {index}")).profile_id

        with ThreadPoolExecutor(max_workers=8) as executor:
            ids = list(executor.map(create, range(8)))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(self.repository.list_profiles()), 8)


if __name__ == "__main__":
    unittest.main()
