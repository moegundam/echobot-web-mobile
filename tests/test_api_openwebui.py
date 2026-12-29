from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_test_context,
)


class OpenWebUiApiTests(unittest.TestCase):
    def test_openwebui_bridge_uses_bearer_token_and_narrow_tool_spec(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
                    "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": "bridge-secret-0123456789abcdef0123456789",
                },
                clear=False,
            ):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_tools=True,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_test_context,
                )

                with TestClient(app) as client:
                    status_missing_user = client.get("/api/openwebui/status")
                    status_authorized = client.get(
                        "/api/openwebui/status",
                        headers={DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"},
                    )
                    missing_token = client.get("/api/openwebui/tools/openapi.json")
                    invalid_token = client.get(
                        "/api/openwebui/tools/openapi.json",
                        headers={"Authorization": "Bearer wrong-secret"},
                    )
                    tool_spec = client.get(
                        "/api/openwebui/tools/openapi.json",
                        headers={
                            "Authorization": (
                                "Bearer bridge-secret-0123456789abcdef0123456789"
                            ),
                        },
                    )

            self.assertEqual(401, status_missing_user.status_code)
            self.assertEqual(200, status_authorized.status_code)
            self.assertFalse(status_authorized.json()["operator_agent_enabled"])
            self.assertEqual(401, missing_token.status_code)
            self.assertEqual("Open WebUI bridge token is invalid", missing_token.json()["detail"])
            self.assertEqual(401, invalid_token.status_code)
            self.assertEqual(200, tool_spec.status_code)
            self.assertEqual(
                {
                    "/api/openwebui/stage/events",
                    "/api/openwebui/chat",
                    "/api/openwebui/sessions",
                },
                set(tool_spec.json()["paths"].keys()),
            )
            self.assertNotIn("/openapi.json", tool_spec.json()["paths"])
            self.assertNotIn("/api/health", tool_spec.json()["paths"])
            paths = tool_spec.json()["paths"]
            stage_schema = paths["/api/openwebui/stage/events"]["post"]["requestBody"]["content"]["application/json"]["schema"]
            chat_schema = paths["/api/openwebui/chat"]["post"]["requestBody"]["content"]["application/json"]["schema"]
            sessions_params = paths["/api/openwebui/sessions"]["get"]["parameters"]
            self.assertIn("target_user_id", stage_schema["required"])
            self.assertIn("emotion", stage_schema["properties"])
            self.assertIn("expression", stage_schema["properties"])
            self.assertIn("motion", stage_schema["properties"])
            self.assertIn("target_user_id", chat_schema["required"])
            self.assertTrue(sessions_params[0]["required"])

    def test_openwebui_bridge_resolves_token_file_and_rejects_ambiguous_sources(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            token_path = workspace / "bridge-token"
            token_path.write_text(
                "file-bridge-secret-0123456789abcdef0123456789\n",
                encoding="utf-8",
            )
            token_file_env = "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN_FILE"

            with patch.dict(
                os.environ,
                {token_file_env: str(token_path)},
                clear=False,
            ):
                os.environ.pop("ECHOBOT_OPENWEBUI_BRIDGE_TOKEN", None)
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_tools=True,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_test_context,
                )
                with TestClient(app) as client:
                    accepted = client.get(
                        "/api/openwebui/tools/openapi.json",
                        headers={
                            "Authorization": (
                                "Bearer file-bridge-secret-0123456789abcdef0123456789"
                            ),
                        },
                    )

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": (
                        "direct-secret-0123456789abcdef0123456789"
                    ),
                    token_file_env: str(token_path),
                },
                clear=False,
            ):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_tools=True,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_test_context,
                )
                with TestClient(app) as client:
                    rejected = client.get(
                        "/api/openwebui/tools/openapi.json",
                        headers={"Authorization": "Bearer direct-secret"},
                    )

            self.assertEqual(200, accepted.status_code)
            self.assertEqual(503, rejected.status_code)
            error_text = json.dumps(rejected.json())
            self.assertNotIn("direct-secret", error_text)
            self.assertNotIn(
                "file-bridge-secret-0123456789abcdef0123456789",
                error_text,
            )
            self.assertNotIn(str(token_path), error_text)

    def test_openwebui_bridge_rejects_weak_bearer_token_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {"ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": "too-short"},
                clear=False,
            ):
                os.environ.pop("ECHOBOT_OPENWEBUI_BRIDGE_TOKEN_FILE", None)
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_tools=True,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_test_context,
                )
                with TestClient(app) as client:
                    response = client.get(
                        "/api/openwebui/tools/openapi.json",
                        headers={"Authorization": "Bearer too-short"},
                    )

            self.assertEqual(503, response.status_code)
            self.assertEqual(
                "Open WebUI bridge token configuration is invalid",
                response.json()["detail"],
            )
