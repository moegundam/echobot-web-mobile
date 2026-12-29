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


class AccessApiTests(unittest.TestCase):
    def test_admin_allowlist_blocks_mutating_admin_apis(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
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

            admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}
            user_headers = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {"enabled": False, "allow_from": [], "bot_token": "secret"},
                "qq": {"enabled": False, "allow_from": [], "client_secret": "secret"},
            }

            with TestClient(app) as client:
                readonly = client.get("/api/channels/config", headers=user_headers)
                blocked_channel_update = client.put(
                    "/api/channels/config",
                    headers=user_headers,
                    json=raw_config,
                )
                blocked_runtime_update = client.patch(
                    "/api/web/runtime",
                    headers=user_headers,
                    json={"file_write_enabled": True},
                )
                blocked_heartbeat_update = client.put(
                    "/api/heartbeat",
                    headers=user_headers,
                    json={"content": "# HEARTBEAT.md\n\n- [ ] blocked\n"},
                )
                blocked_session_mutations = [
                    client.post(
                        "/api/sessions",
                        headers=user_headers,
                        json={
                            "name": "blocked-configured-session",
                            "channel_type": "telegram",
                            "channel_integration_id": "telegram",
                        },
                    ),
                    client.put(
                        "/api/sessions/default/role",
                        headers=user_headers,
                        json={"role_name": "default"},
                    ),
                    client.put(
                        "/api/sessions/default/channel-binding",
                        headers=user_headers,
                        json={"channel_type": "", "channel_integration_id": ""},
                    ),
                    client.put(
                        "/api/sessions/default/configuration",
                        headers=user_headers,
                        json={
                            "role_name": "default",
                            "route_mode": "chat_only",
                            "channel_type": "",
                            "channel_integration_id": "",
                        },
                    ),
                ]
                allowed_channel_update = client.put(
                    "/api/channels/config",
                    headers=admin_headers,
                    json=raw_config,
                )
                allowed_session_create = client.post(
                    "/api/sessions",
                    headers=admin_headers,
                    json={"name": "admin-session"},
                )

            self.assertEqual(403, readonly.status_code)
            self.assertEqual(403, blocked_channel_update.status_code)
            self.assertEqual("Admin access is required", blocked_channel_update.json()["detail"])
            self.assertEqual(403, blocked_runtime_update.status_code)
            self.assertEqual(403, blocked_heartbeat_update.status_code)
            self.assertTrue(blocked_session_mutations)
            self.assertTrue(
                all(response.status_code == 403 for response in blocked_session_mutations),
            )
            self.assertEqual(200, allowed_channel_update.status_code)
            self.assertEqual(200, allowed_session_create.status_code)

    def test_non_admin_user_cannot_enable_or_request_agent_route_modes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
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

            admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}
            user_headers = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}

            with TestClient(app) as client:
                admin_session = client.post(
                    "/api/sessions",
                    headers=admin_headers,
                    json={"name": "admin-agent", "route_mode": "force_agent"},
                )
                user_session = client.post(
                    "/api/sessions",
                    headers=user_headers,
                    json={"name": "user-chat", "route_mode": "chat_only"},
                )
                force_agent_chat = client.post(
                    "/api/chat",
                    headers=user_headers,
                    json={
                        "session_name": "user-chat",
                        "prompt": "run a tool",
                        "route_mode": "force_agent",
                    },
                )
                automatic_agent_chat = client.post(
                    "/api/chat",
                    headers=user_headers,
                    json={
                        "session_name": "user-chat",
                        "prompt": "decide whether to run a tool",
                        "route_mode": "auto",
                    },
                )
                force_agent_session = client.put(
                    "/api/sessions/user-chat/route-mode",
                    headers=user_headers,
                    json={"route_mode": "force_agent"},
                )
                admin_force_agent_session = client.put(
                    "/api/sessions/admin-agent/route-mode",
                    headers=admin_headers,
                    json={"route_mode": "force_agent"},
                )

            self.assertEqual(200, admin_session.status_code)
            self.assertEqual(200, user_session.status_code)
            self.assertEqual(403, force_agent_chat.status_code)
            self.assertEqual(403, automatic_agent_chat.status_code)
            self.assertEqual(
                "Agent route mode requires operator access",
                force_agent_chat.json()["detail"],
            )
            self.assertEqual(403, force_agent_session.status_code)
            self.assertEqual(200, admin_force_agent_session.status_code)

    def test_non_admin_chat_stream_returns_ndjson_error_for_agent_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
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

            user_headers = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            with TestClient(app) as client:
                with client.stream(
                    "POST",
                    "/api/chat/stream",
                    headers=user_headers,
                    json={
                        "session_name": "user-chat",
                        "prompt": "run a tool",
                        "route_mode": "force_agent",
                    },
                ) as response:
                    events = [json.loads(line) for line in response.iter_lines() if line]

            self.assertEqual(200, response.status_code)
            self.assertEqual(
                [
                    {
                        "type": "error",
                        "message": "Agent route mode requires operator access",
                        "status_code": 403,
                    }
                ],
                events,
            )
