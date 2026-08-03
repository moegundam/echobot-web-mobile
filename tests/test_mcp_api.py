from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from echobot.app.auth import (
    AdminAccessConfig,
    OperatorAccessConfig,
    TrustedUserConfig,
)
from echobot.app.create_app import create_app
from echobot.app.routers import mcp_servers
from echobot.app.state import get_app_runtime, require_admin_user
from echobot.mcp import MCPClientError, MCPProfileConflictError
from echobot.runtime.bootstrap import RuntimeOptions


class _FakeManager:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.runtime_dependency_calls = 0
        self.discovery_error: MCPClientError | None = None
        self.health_error: MCPClientError | None = None
        self.profile = {
            "profile_id": "mcp_123456789abc",
            "name": "Reference",
            "transport": "streamable_http",
            "enabled": False,
            "url": "https://mcp.example.test/mcp",
            "command": "",
            "args": [],
            "cwd": "",
            "secret_env_name": "",
            "timeout_seconds": 15,
            "max_output_bytes": 32768,
            "allowed_tools": [],
            "discovered_tools": [],
            "revision": 1,
            "created_at": "2026-08-03T00:00:00+00:00",
            "updated_at": "2026-08-03T00:00:00+00:00",
            "last_discovered_at": "",
            "secret_configured": True,
            "secret_configuration_error": False,
            "health": {
                "status": "unknown",
                "checked_at": "",
                "latency_ms": 0,
                "tool_count": 0,
                "error_code": "",
            },
        }

    async def list_profiles(self):
        self.calls.append(("list",))
        return [dict(self.profile)]

    async def get_profile(self, profile_id):
        self.calls.append(("get", profile_id))
        return dict(self.profile)

    async def create_profile(self, payload):
        self.calls.append(("create", payload))
        return dict(self.profile)

    async def update_profile(self, profile_id, payload, *, expected_revision=None):
        self.calls.append(("update", profile_id, payload, expected_revision))
        return {**self.profile, **payload, "revision": self.profile["revision"] + 1}

    async def delete_profile(self, profile_id, *, expected_revision=None):
        self.calls.append(("delete", profile_id, expected_revision))

    async def discover(self, profile_id):
        self.calls.append(("discover", profile_id))
        if self.discovery_error is not None:
            raise self.discovery_error
        return dict(self.profile)

    async def check_health(self, profile_id):
        self.calls.append(("check_health", profile_id))
        if self.health_error is not None:
            raise self.health_error
        return {"status": "ok", "error_code": ""}

    async def health_snapshot(self, profile_id):
        self.calls.append(("health", profile_id))
        return dict(self.profile["health"])


def build_test_app(manager: _FakeManager, *, admin: bool) -> FastAPI:
    app = FastAPI()
    app.include_router(mcp_servers.router, prefix="/api")
    runtime = SimpleNamespace(context=SimpleNamespace(mcp_manager=manager))
    app.state.runtime = runtime
    async def resolve_runtime():
        manager.runtime_dependency_calls += 1
        return runtime

    app.dependency_overrides[get_app_runtime] = resolve_runtime
    if admin:
        app.dependency_overrides[require_admin_user] = lambda: "admin@example.test"
    else:
        app.state.trusted_user_config = TrustedUserConfig(enabled=True, required=True)
        app.state.admin_access_config = AdminAccessConfig(
            allowlist=frozenset({"admin@example.test"}),
            required=True,
        )
        app.state.operator_access_config = OperatorAccessConfig()
    return app


class MCPApiTests(unittest.TestCase):
    def test_create_app_registers_the_admin_mcp_contract(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(os.environ, {}, clear=True):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        env_file="missing.env",
                        no_memory=True,
                        no_skills=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / "channels.json",
                )

        paths = app.openapi()["paths"]
        self.assertEqual(
            {
                "/api/mcp/servers": {"get", "post"},
                "/api/mcp/servers/{profile_id}": {"get", "patch", "delete"},
                "/api/mcp/servers/{profile_id}/discover": {"post"},
                "/api/mcp/servers/{profile_id}/health": {"get", "post"},
            },
            {
                path: set(paths[path])
                for path in paths
                if path.startswith("/api/mcp/")
            },
        )

    def test_non_admin_cannot_read_or_mutate_mcp_profiles(self):
        manager = _FakeManager()
        with TestClient(build_test_app(manager, admin=False)) as client:
            requests = (
                client.get("/api/mcp/servers"),
                client.post(
                    "/api/mcp/servers",
                    json={
                        "name": "Reference",
                        "transport": "streamable_http",
                        "url": "https://mcp.example.test/mcp",
                    },
                ),
                client.post("/api/mcp/servers/mcp_123456789abc/discover"),
            )

        self.assertEqual([response.status_code for response in requests], [403, 403, 403])
        self.assertEqual(manager.calls, [])
        self.assertEqual(manager.runtime_dependency_calls, 0)

    def test_admin_crud_contract_never_returns_secret_ref(self):
        manager = _FakeManager()
        with TestClient(build_test_app(manager, admin=True)) as client:
            listed = client.get("/api/mcp/servers")
            created = client.post(
                "/api/mcp/servers",
                json={
                    "name": "Reference",
                    "transport": "streamable_http",
                    "url": "https://mcp.example.test/mcp",
                    "secret_ref": "MCP_REFERENCE_TOKEN",
                },
            )
            updated = client.patch(
                "/api/mcp/servers/mcp_123456789abc",
                json={
                    "expected_revision": 1,
                    "enabled": True,
                    "allowed_tools": [
                        {
                            "name": "lookup",
                            "risk": "external",
                            "permissions": ["network_public"],
                        }
                    ],
                },
            )
            deleted = client.delete(
                "/api/mcp/servers/mcp_123456789abc?expected_revision=2"
            )

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(deleted.status_code, 204)
        self.assertNotIn("secret_ref", str(listed.json()))
        self.assertNotIn("secret_ref", str(created.json()))
        create_call = next(call for call in manager.calls if call[0] == "create")
        self.assertEqual(create_call[1]["secret_ref"], "MCP_REFERENCE_TOKEN")
        update_call = next(call for call in manager.calls if call[0] == "update")
        self.assertEqual(update_call[3], 1)
        self.assertEqual(update_call[2]["allowed_tools"][0]["risk"], "external")

    def test_discovery_failure_returns_only_stable_code(self):
        manager = _FakeManager()
        manager.discovery_error = MCPClientError("connection_failed")
        with TestClient(build_test_app(manager, admin=True)) as client:
            response = client.post(
                "/api/mcp/servers/mcp_123456789abc/discover"
            )

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json(),
            {
                "detail": {
                    "code": "connection_failed",
                    "message": "MCP discovery failed",
                }
            },
        )
        self.assertNotIn("mcp.example.test", response.text)

    def test_live_health_failure_returns_only_stable_code(self):
        manager = _FakeManager()
        manager.health_error = MCPClientError("maintenance_disabled")
        with TestClient(build_test_app(manager, admin=True)) as client:
            response = client.post("/api/mcp/servers/mcp_123456789abc/health")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json(),
            {
                "detail": {
                    "code": "maintenance_disabled",
                    "message": "MCP health check failed",
                }
            },
        )
        self.assertNotIn("mcp.example.test", response.text)

    def test_request_models_reject_extra_fields_and_low_risk_classification(self):
        manager = _FakeManager()
        with TestClient(build_test_app(manager, admin=True)) as client:
            extra = client.post(
                "/api/mcp/servers",
                json={
                    "name": "Reference",
                    "transport": "streamable_http",
                    "url": "https://mcp.example.test/mcp",
                    "token": "must-not-be-accepted",
                },
            )
            low_risk = client.patch(
                "/api/mcp/servers/mcp_123456789abc",
                json={
                    "allowed_tools": [
                        {"name": "lookup", "risk": "read", "permissions": []}
                    ]
                },
            )

        self.assertEqual(extra.status_code, 422)
        self.assertEqual(low_risk.status_code, 422)
        self.assertEqual(manager.calls, [])

    def test_router_maps_revision_conflict_to_409(self):
        manager = _FakeManager()

        async def conflict(*args, **kwargs):
            raise MCPProfileConflictError("revision conflict")

        manager.update_profile = conflict
        with TestClient(build_test_app(manager, admin=True)) as client:
            response = client.patch(
                "/api/mcp/servers/mcp_123456789abc",
                json={"expected_revision": 1, "enabled": True},
            )

        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()
