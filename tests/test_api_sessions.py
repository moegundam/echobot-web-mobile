from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER, user_storage_key
from echobot.channels.platforms.telegram import TelegramChannel
from echobot.runtime.bootstrap import RuntimeOptions
from echobot.app.routers.stage import subscribe_stage_events

from app_api_fixtures import (
    _start_ready_test_telegram,
    build_test_asr_service,
    build_test_context,
    build_test_tts_service,
    make_chat_text_bytes,
)


class SessionApiTests(unittest.TestCase):
    def test_trusted_user_header_isolates_sessions_jobs_and_attachments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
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

            alpha_headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
            beta_headers = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}

            with TestClient(app) as client:
                alpha_session = client.post(
                    "/api/sessions",
                    json={"name": "demo"},
                    headers=alpha_headers,
                )
                alpha_reply = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "ping",
                    },
                    headers=alpha_headers,
                )
                alpha_upload = client.post(
                    "/api/attachments/files",
                    files={
                        "file": (
                            "note.txt",
                            make_chat_text_bytes(),
                            "text/plain",
                        )
                    },
                    headers=alpha_headers,
                )
                alpha_job = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                    headers=alpha_headers,
                )
                alpha_jobs = client.get(
                    "/api/chat/jobs?session_name=demo",
                    headers=alpha_headers,
                )
                beta_sessions = client.get("/api/sessions", headers=beta_headers)
                beta_demo = client.get("/api/sessions/demo", headers=beta_headers)
                beta_jobs = client.get(
                    "/api/chat/jobs?session_name=demo",
                    headers=beta_headers,
                )
                beta_download = client.get(
                    alpha_upload.json()["download_url"],
                    headers=beta_headers,
                )

            self.assertEqual(200, alpha_session.status_code)
            self.assertEqual(200, alpha_reply.status_code)
            self.assertEqual("pong", alpha_reply.json()["response"])
            self.assertEqual(200, alpha_upload.status_code)
            self.assertIn(
                f".echobot/users/{user_storage_key('alpha@example.test')}/attachments/",
                alpha_upload.json()["workspace_path"],
            )
            self.assertEqual(200, alpha_job.status_code)
            self.assertTrue(alpha_job.json()["job_id"])
            self.assertEqual(200, alpha_jobs.status_code)
            self.assertEqual(1, len(alpha_jobs.json()["jobs"]))
            self.assertEqual(200, beta_sessions.status_code)
            self.assertNotIn("demo", [item["name"] for item in beta_sessions.json()])
            self.assertEqual(404, beta_demo.status_code)
            self.assertEqual(200, beta_jobs.status_code)
            self.assertEqual([], beta_jobs.json()["jobs"])
            self.assertEqual(404, beta_download.status_code)

    def test_trusted_user_header_applies_to_asr_websocket(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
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
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            with TestClient(app) as client:
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect("/api/web/asr/ws"):
                        pass

                with client.websocket_connect(
                    "/api/web/asr/ws",
                    headers={DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"},
                ) as websocket:
                    ready = websocket.receive_json()

            self.assertEqual("ready", ready["type"])
            self.assertEqual(16000, ready["sample_rate"])

    def test_trusted_user_header_isolates_asr_provider_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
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
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            alpha_headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
            beta_headers = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}

            with TestClient(app) as client:
                alpha_initial = client.get("/api/web/config", headers=alpha_headers)
                beta_initial = client.get("/api/web/config", headers=beta_headers)
                updated = client.patch(
                    "/api/web/asr/provider",
                    json={"provider": "backup-asr"},
                    headers=alpha_headers,
                )
                alpha_config = client.get("/api/web/config", headers=alpha_headers)
                beta_config = client.get("/api/web/config", headers=beta_headers)

            self.assertEqual(200, alpha_initial.status_code)
            self.assertEqual("fake-asr", alpha_initial.json()["asr"]["selected_asr_provider"])
            self.assertEqual(200, beta_initial.status_code)
            self.assertEqual("fake-asr", beta_initial.json()["asr"]["selected_asr_provider"])
            self.assertEqual(200, updated.status_code)
            self.assertEqual("backup-asr", updated.json()["selected_asr_provider"])
            self.assertEqual(200, alpha_config.status_code)
            self.assertEqual("backup-asr", alpha_config.json()["asr"]["selected_asr_provider"])
            self.assertEqual(200, beta_config.status_code)
            self.assertEqual("fake-asr", beta_config.json()["asr"]["selected_asr_provider"])

            alpha_settings_path = (
                workspace
                / ".echobot"
                / "users"
                / user_storage_key("alpha@example.test")
                / "runtime_settings.json"
            )
            beta_settings_path = (
                workspace
                / ".echobot"
                / "users"
                / user_storage_key("beta@example.test")
                / "runtime_settings.json"
            )
            alpha_settings = json.loads(alpha_settings_path.read_text(encoding="utf-8"))
            self.assertEqual("backup-asr", alpha_settings["selected_asr_provider"])
            if beta_settings_path.exists():
                beta_settings = json.loads(beta_settings_path.read_text(encoding="utf-8"))
                self.assertNotIn("selected_asr_provider", beta_settings)

    def test_stage_event_api_validates_and_scopes_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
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

            alpha_headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
            beta_headers = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}

            with TestClient(app) as client:
                wrong_content_type = client.post(
                    "/api/stage/events",
                    content="{}",
                    headers={
                        **alpha_headers,
                        "content-type": "text/plain",
                    },
                )
                malformed_json = client.post(
                    "/api/stage/events",
                    content=b"{",
                    headers={
                        **alpha_headers,
                        "content-type": "application/json",
                    },
                )
                too_large_text = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "assistant_final",
                        "session_name": "demo",
                        "text": "x" * 8193,
                    },
                    headers=alpha_headers,
                )
                too_large_metadata = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "assistant_final",
                        "session_name": "demo",
                        "text": "hello",
                        "metadata": {"payload": "x" * 4097},
                    },
                    headers=alpha_headers,
                )
                alpha_event = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "assistant_final",
                        "session_name": "demo",
                        "text": "hello stage",
                        "speaker": "Echo",
                        "source": "messenger",
                        "emotion": "joy",
                        "expression": "smile.exp3.json",
                        "motion": "wave.motion3.json",
                    },
                    headers=alpha_headers,
                )
                beta_event = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "assistant_final",
                        "session_name": "demo",
                        "text": "beta stage",
                        "source": "messenger",
                    },
                    headers=beta_headers,
                )

                runtime = app.state.runtime
                alpha_history = runtime.stage_event_broker.history(
                    user_storage_key("alpha@example.test"),
                    "demo",
                )
                beta_history = runtime.stage_event_broker.history(
                    user_storage_key("beta@example.test"),
                    "demo",
                )
                alpha_other_session = runtime.stage_event_broker.history(
                    user_storage_key("alpha@example.test"),
                    "other",
                )

            self.assertEqual(415, wrong_content_type.status_code)
            self.assertEqual(400, malformed_json.status_code)
            self.assertEqual(400, too_large_text.status_code)
            self.assertEqual(400, too_large_metadata.status_code)
            self.assertEqual(200, alpha_event.status_code)
            self.assertRegex(alpha_event.json()["event_id"], r"^evt_[A-Za-z0-9_-]+$")
            self.assertEqual("assistant_final", alpha_event.json()["kind"])
            self.assertEqual("joy", alpha_event.json()["emotion"])
            self.assertEqual("smile.exp3.json", alpha_event.json()["expression"])
            self.assertEqual("wave.motion3.json", alpha_event.json()["motion"])
            self.assertEqual(200, beta_event.status_code)
            self.assertEqual(["hello stage"], [item.text for item in alpha_history])
            self.assertEqual(["beta stage"], [item.text for item in beta_history])
            self.assertEqual([], alpha_other_session)

    def test_stage_event_sse_route_replays_published_event(self) -> None:
        async def read_first_sse_payload(runtime) -> tuple[str, dict[str, str], str]:
            response = await subscribe_stage_events(
                session_name="demo",
                runtime=runtime,
            )
            iterator = response.body_iterator
            try:
                payload = await asyncio.wait_for(anext(iterator), timeout=0.2)
            finally:
                close = getattr(iterator, "aclose", None)
                if close is not None:
                    await close()
            return response.media_type or "", dict(response.headers), payload

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                published = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "assistant_delta",
                        "session_name": "demo",
                        "text": "po",
                        "speaker": "EchoBot",
                        "source": "messenger",
                    },
                )
                media_type, headers, payload = asyncio.run(
                    read_first_sse_payload(app.state.runtime),
                )

            self.assertEqual(200, published.status_code)
            self.assertEqual("text/event-stream", media_type)
            self.assertIn("x-accel-buffering", headers)
            self.assertIn("event: assistant_delta", payload)
            self.assertIn('"text": "po"', payload)
            self.assertIn('"source": "messenger"', payload)

    def test_session_and_chat_endpoints_share_runtime_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                created = client.post("/api/sessions", json={"name": "demo"})
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "ping",
                    },
                )
                current = client.get("/api/sessions/current")
                detail = client.get("/api/sessions/demo")

            self.assertEqual(200, created.status_code)
            self.assertEqual("demo", created.json()["name"])
            self.assertEqual(200, replied.status_code)
            self.assertEqual("demo", replied.json()["session_name"])
            self.assertEqual("pong", replied.json()["response"])
            self.assertEqual("pong", replied.json()["response_content"])
            self.assertFalse(replied.json()["delegated"])
            self.assertTrue(replied.json()["completed"])
            self.assertEqual("default", replied.json()["role_name"])
            self.assertEqual(200, current.status_code)
            self.assertEqual("demo", current.json()["name"])
            self.assertEqual(200, detail.status_code)
            self.assertEqual("default", detail.json()["role_name"])
            self.assertEqual("auto", detail.json()["route_mode"])
            self.assertEqual(2, len(detail.json()["history"]))
            self.assertEqual("user", detail.json()["history"][0]["role"])
            self.assertEqual("assistant", detail.json()["history"][1]["role"])

    def test_session_create_can_bind_character_and_channel_integration(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                role = client.post(
                    "/api/roles",
                    json={
                        "name": "Session Host",
                        "prompt": "# Session Host\n\nOperate this session.",
                    },
                )
                character = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Telegram Host",
                        "prompt": "# Telegram Host\n\nUse Telegram by default.",
                        "default_channel_type": "telegram",
                        "default_channel_integration_id": "telegram",
                    },
                )
                with patch.object(
                    TelegramChannel,
                    "start",
                    _start_ready_test_telegram,
                ):
                    client.put(
                        "/api/channels/config",
                        json={
                            "telegram": {
                                "enabled": True,
                                "allow_from": ["12345"],
                                "mirror_to_stage": False,
                                "stage_session_name": "other-stage",
                                "bot_token": "session-channel-secret",
                            },
                            "discord": {
                                "enabled": False,
                                "allow_from": ["discord-user"],
                                "mirror_to_stage": False,
                                "stage_session_name": "other-stage",
                                "webhook_url": "https://discord.example/webhook",
                                "webhook_secret": "discord-secret",
                            },
                        },
                    )
                default_bound = client.post(
                    "/api/sessions",
                    json={
                        "name": "Character Default Session",
                        "role_name": "Telegram Host",
                        "route_mode": "chat_only",
                    },
                )
                listed = client.get("/api/sessions")
                created = client.post(
                    "/api/sessions",
                    json={
                        "name": "Live Session",
                        "role_name": "Session Host",
                        "route_mode": "chat_only",
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                detail = client.get("/api/sessions/live-session")
                context = client.get("/api/sessions/live-session/runtime-context")

            self.assertEqual(200, role.status_code)
            self.assertEqual(200, character.status_code)
            self.assertEqual(200, default_bound.status_code)
            self.assertEqual("character-default-session", default_bound.json()["name"])
            self.assertEqual("telegram-host", default_bound.json()["role_name"])
            self.assertEqual("telegram", default_bound.json()["channel_type"])
            self.assertEqual("telegram", default_bound.json()["channel_integration_id"])
            default_summary = next(
                item for item in listed.json() if item["name"] == "character-default-session"
            )
            self.assertEqual("telegram-host", default_summary["role_name"])
            self.assertEqual("telegram", default_summary["channel_integration_id"])
            self.assertEqual(200, created.status_code)
            self.assertEqual("live-session", created.json()["name"])
            self.assertEqual("session-host", created.json()["role_name"])
            self.assertEqual("chat_only", created.json()["route_mode"])
            self.assertEqual("discord", created.json()["channel_type"])
            self.assertEqual("discord", created.json()["channel_integration_id"])
            self.assertEqual(200, detail.status_code)
            self.assertEqual("session-host", detail.json()["role_name"])
            self.assertEqual("discord", detail.json()["channel_integration_id"])
            self.assertEqual(200, context.status_code)
            self.assertEqual("session-host", context.json()["role_name"])
            self.assertEqual("discord", context.json()["channel"]["id"])
            context_text = json.dumps(context.json())
            self.assertNotIn("session-channel-secret", context_text)

    def test_session_channel_binding_can_be_updated_after_creation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                with patch.object(
                    TelegramChannel,
                    "start",
                    _start_ready_test_telegram,
                ):
                    client.put(
                        "/api/channels/config",
                        json={
                            "telegram": {
                                "enabled": True,
                                "allow_from": ["12345"],
                                "mirror_to_stage": True,
                                "stage_session_name": "legacy-stage",
                                "bot_token": "session-channel-secret",
                            },
                            "discord": {
                                "enabled": True,
                                "allow_from": ["discord-user"],
                                "mirror_to_stage": True,
                                "stage_session_name": "discord-stage",
                                "webhook_url": "https://discord.example/webhook",
                                "webhook_secret": "discord-secret",
                            },
                        },
                    )
                client.post("/api/sessions", json={"name": "ops-room"})
                updated = client.put(
                    "/api/sessions/ops-room/channel-binding",
                    json={
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                context = client.get("/api/sessions/ops-room/runtime-context")
                cleared = client.put(
                    "/api/sessions/ops-room/channel-binding",
                    json={
                        "channel_type": "",
                        "channel_integration_id": "",
                    },
                )

            self.assertEqual(200, updated.status_code)
            self.assertEqual("discord", updated.json()["channel_type"])
            self.assertEqual("discord", updated.json()["channel_integration_id"])
            self.assertEqual(200, context.status_code)
            self.assertEqual("discord", context.json()["channel"]["id"])
            self.assertEqual(200, cleared.status_code)
            self.assertEqual("", cleared.json()["channel_type"])
            self.assertEqual("", cleared.json()["channel_integration_id"])

    def test_session_configuration_updates_role_route_and_channel_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                role = client.post(
                    "/api/roles",
                    json={
                        "name": "Atomic Host",
                        "prompt": "# Atomic Host\n\nOperate this session.",
                    },
                )
                created = client.post(
                    "/api/sessions",
                    json={"name": "atomic-session", "route_mode": "chat_only"},
                )
                updated = client.put(
                    "/api/sessions/atomic-session/configuration",
                    json={
                        "role_name": "atomic-host",
                        "route_mode": "force_agent",
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                detail = client.get("/api/sessions/atomic-session")

            self.assertEqual(200, role.status_code)
            self.assertEqual(200, created.status_code)
            self.assertEqual(200, updated.status_code)
            self.assertEqual("atomic-host", updated.json()["role_name"])
            self.assertEqual("force_agent", updated.json()["route_mode"])
            self.assertEqual("discord", updated.json()["channel_type"])
            self.assertEqual("discord", updated.json()["channel_integration_id"])
            self.assertEqual(updated.json(), detail.json())

    def test_session_configuration_conflict_keeps_all_previous_values(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                role = client.post(
                    "/api/roles",
                    json={
                        "name": "Rejected Host",
                        "prompt": "# Rejected Host\n\nThis update must roll back.",
                    },
                )
                first = client.post(
                    "/api/sessions",
                    json={
                        "name": "bound-session",
                        "route_mode": "chat_only",
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                second = client.post(
                    "/api/sessions",
                    json={"name": "unchanged-session", "route_mode": "chat_only"},
                )
                rejected = client.put(
                    "/api/sessions/unchanged-session/configuration",
                    json={
                        "role_name": "rejected-host",
                        "route_mode": "force_agent",
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                detail = client.get("/api/sessions/unchanged-session")

            self.assertEqual(200, role.status_code)
            self.assertEqual(200, first.status_code)
            self.assertEqual(200, second.status_code)
            self.assertEqual(409, rejected.status_code)
            self.assertEqual("default", detail.json()["role_name"])
            self.assertEqual("chat_only", detail.json()["route_mode"])
            self.assertEqual("", detail.json()["channel_type"])
            self.assertEqual("", detail.json()["channel_integration_id"])

    def test_unbound_session_does_not_inherit_stage_mirror_channel(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                configured = client.put(
                    "/api/channels/config",
                    json={
                        "discord": {
                            "enabled": False,
                            "allow_from": [],
                            "mirror_to_stage": True,
                            "stage_session_name": "unbound-stage",
                            "webhook_url": "https://discord.example/webhook",
                            "webhook_secret": "test-secret",
                        }
                    },
                )
                created = client.post(
                    "/api/sessions",
                    json={"name": "unbound-stage", "route_mode": "chat_only"},
                )
                context = client.get(
                    "/api/sessions/unbound-stage/runtime-context"
                )

            self.assertEqual(200, configured.status_code)
            self.assertEqual(200, created.status_code)
            self.assertEqual(200, context.status_code)
            self.assertIsNone(context.json()["channel"])

    def test_session_runtime_context_redacts_character_prompt_and_source_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                created = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Private Prompt Host",
                        "prompt": "# Private Prompt\n\nNever expose this instruction.",
                        "llm_model_id": "a",
                    },
                )
                session = client.post(
                    "/api/sessions",
                    json={
                        "name": "private-prompt-session",
                        "role_name": "private-prompt-host",
                        "route_mode": "chat_only",
                    },
                )
                context = client.get(
                    "/api/sessions/private-prompt-session/runtime-context"
                )

            self.assertEqual(200, created.status_code)
            self.assertEqual(200, session.status_code)
            self.assertEqual(200, context.status_code)
            character = context.json()["character"]
            self.assertEqual("private-prompt-host", character["name"])
            self.assertNotIn("prompt", character)
            self.assertNotIn("source_path", character)

    def test_console_role_and_route_overrides_do_not_change_admin_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                role = client.post(
                    "/api/roles",
                    json={
                        "name": "Console Preview Host",
                        "prompt": "# Console Preview Host\n\nTemporary preview only.",
                    },
                )
                session = client.post(
                    "/api/sessions",
                    json={"name": "preview-session", "route_mode": "chat_only"},
                )
                override = client.put(
                    "/api/sessions/preview-session/runtime-overrides",
                    json={
                        "role_name": "console-preview-host",
                        "route_mode": "force_agent",
                    },
                )
                detail = client.get("/api/sessions/preview-session")
                context = client.get("/api/sessions/preview-session/runtime-context")

            self.assertEqual(200, role.status_code)
            self.assertEqual(200, session.status_code)
            self.assertEqual(200, override.status_code)
            self.assertEqual("default", detail.json()["role_name"])
            self.assertEqual("chat_only", detail.json()["route_mode"])
            self.assertEqual("console-preview-host", context.json()["role_name"])
            self.assertEqual("force_agent", context.json()["route_mode"])

    def test_chat_turn_role_override_does_not_persist_to_session_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                role = client.post(
                    "/api/roles",
                    json={
                        "name": "Turn Preview Host",
                        "prompt": "# Turn Preview Host\n\nTemporary turn only.",
                    },
                )
                session = client.post(
                    "/api/sessions",
                    json={"name": "turn-preview", "route_mode": "chat_only"},
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "turn-preview",
                        "prompt": "ping",
                        "role_name": "turn-preview-host",
                        "route_mode": "chat_only",
                    },
                )
                detail = client.get("/api/sessions/turn-preview")

            self.assertEqual(200, role.status_code)
            self.assertEqual(200, session.status_code)
            self.assertEqual(200, replied.status_code)
            self.assertEqual("turn-preview-host", replied.json()["role_name"])
            self.assertEqual("default", detail.json()["role_name"])
            self.assertEqual("chat_only", detail.json()["route_mode"])

    def test_deleting_voice_profile_clears_character_binding_and_runtime_ghost(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                voice = client.post(
                    "/api/voice-models",
                    json={"name": "Temporary Voice", "source_profile_id": "a"},
                )
                voice_id = voice.json()["id"]
                updated_voice = client.patch(
                    f"/api/voice-models/{voice_id}",
                    json={
                        "tts": {
                            "provider": "openai-compatible",
                            "model": "deleted-tts-model",
                            "voice": "deleted-voice",
                        },
                        "stt": {
                            "provider": "openai-transcriptions",
                            "model": "deleted-stt-model",
                        },
                    },
                )
                character = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Voice Delete Host",
                        "prompt": "# Voice Delete Host",
                        "llm_model_id": "a",
                        "voice_profile_id": voice_id,
                    },
                )
                session = client.post(
                    "/api/sessions",
                    json={
                        "name": "voice-delete-session",
                        "role_name": "voice-delete-host",
                        "route_mode": "chat_only",
                    },
                )
                override = client.put(
                    "/api/sessions/voice-delete-session/runtime-overrides",
                    json={"voice_profile_id": voice_id},
                )
                before = client.get(
                    "/api/sessions/voice-delete-session/runtime-context"
                )
                deleted = client.delete(f"/api/voice-models/{voice_id}")
                character_after = client.get(
                    "/api/character-profiles/voice-delete-host"
                )
                after = client.get(
                    "/api/sessions/voice-delete-session/runtime-context"
                )
                stored_override = (
                    client.app.state.runtime.session_runtime_override_service.get_override(
                        "voice-delete-session",
                    )
                )

            self.assertEqual(200, voice.status_code)
            self.assertEqual(200, updated_voice.status_code)
            self.assertEqual(200, character.status_code)
            self.assertEqual(200, session.status_code)
            self.assertEqual(200, override.status_code)
            self.assertEqual(voice_id, before.json()["voice_profile"]["id"])
            self.assertEqual(200, deleted.status_code)
            self.assertEqual("", character_after.json()["voice_profile_id"])
            self.assertNotIn("voice_profile_id", stored_override)
            self.assertIsNotNone(after.json()["voice_profile"])
            self.assertNotEqual(voice_id, after.json()["voice_profile"]["id"])

    def test_session_channel_binding_rejects_ambiguous_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                first = client.post(
                    "/api/sessions",
                    json={
                        "name": "telegram-stage",
                        "channel_type": "telegram",
                        "channel_integration_id": "telegram",
                    },
                )
                duplicate = client.post(
                    "/api/sessions",
                    json={
                        "name": "telegram-duplicate",
                        "channel_type": "telegram",
                        "channel_integration_id": "telegram",
                    },
                )
                sessions = client.get("/api/sessions")

            self.assertEqual(200, first.status_code)
            self.assertEqual(409, duplicate.status_code)
            self.assertIn("telegram-stage", duplicate.json()["detail"])
            self.assertNotIn(
                "telegram-duplicate",
                [item["name"] for item in sessions.json()],
            )
