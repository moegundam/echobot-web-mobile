from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER, user_storage_key
from echobot.app.runtime import AppRuntime
from echobot.channels import ChannelAddress
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    FakeASRService,
    _wait_for_session_messages,
    build_test_context,
    build_test_tts_service,
)


class AppApiTests(unittest.TestCase):
    def test_runtime_context_supports_private_revision_etags(self) -> None:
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
                created = client.post("/api/sessions", json={"name": "etag-demo"})
                first = client.get("/api/sessions/etag-demo/runtime-context")
                etag = first.headers.get("etag")
                unchanged = client.get(
                    "/api/sessions/etag-demo/runtime-context",
                    headers={"If-None-Match": str(etag)},
                )
                weak_match = client.get(
                    "/api/sessions/etag-demo/runtime-context",
                    headers={"If-None-Match": f"W/{etag}"},
                )

            self.assertEqual(200, created.status_code)
            self.assertEqual(200, first.status_code)
            self.assertIsNotNone(etag)
            self.assertTrue(str(etag).startswith('"ctx-'))
            self.assertEqual("private, no-cache", first.headers["cache-control"])
            self.assertIn("Authorization", first.headers["vary"])
            self.assertEqual(304, unchanged.status_code)
            self.assertEqual(b"", unchanged.content)
            self.assertEqual(etag, unchanged.headers.get("etag"))
            self.assertEqual(304, weak_match.status_code)

    def test_health_and_channel_endpoints_work(self) -> None:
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
                readiness = client.get("/healthz")
                health = client.get("/api/health")
                definitions = client.get("/api/channels/definitions")
                config = client.get("/api/channels/config")
                roles = client.get("/api/roles")

            self.assertEqual(200, readiness.status_code)
            self.assertEqual({"status": "ok"}, readiness.json())
            self.assertEqual(200, health.status_code)
            self.assertEqual("ok", health.json()["status"])
            self.assertEqual(workspace.name, health.json()["workspace_name"])
            self.assertNotIn("workspace", health.json())
            self.assertNotIn("storage_root", health.json())
            self.assertEqual("default", health.json()["current_session"])
            self.assertEqual("default", health.json()["current_role"])
            self.assertEqual(200, definitions.status_code)
            self.assertEqual(
                ["console", "telegram", "discord", "qq"],
                [item["name"] for item in definitions.json()],
            )
            self.assertEqual(200, config.status_code)
            self.assertIn("telegram", config.json())
            self.assertEqual(200, roles.status_code)
            self.assertEqual(["default"], [item["name"] for item in roles.json()])

    def test_channel_config_api_redacts_gateway_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )

            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "stage",
                    "bot_token": "telegram-secret-token",
                    "proxy": "socks5://127.0.0.1:1080",
                    "reply_to_message": True,
                    "drop_pending_updates": False,
                },
                "discord": {
                    "enabled": False,
                    "allow_from": ["discord-user"],
                    "mirror_to_stage": True,
                    "stage_session_name": "stage",
                    "bot_token": "discord-secret-token",
                    "webhook_url": "https://discord.com/api/webhooks/1/token",
                    "webhook_secret": "discord-webhook-secret",
                    "application_id": "discord-app-id",
                    "guild_id": "discord-guild-id",
                },
                "qq": {
                    "enabled": False,
                    "allow_from": ["qq-user"],
                    "app_id": "qq-app-id",
                    "client_secret": "qq-client-secret",
                },
            }

            with TestClient(app) as client:
                updated = client.put("/api/channels/config", json=raw_config)
                fetched = client.get("/api/channels/config")

            self.assertEqual(200, updated.status_code)
            self.assertEqual(200, fetched.status_code)
            for payload in [updated.json(), fetched.json()]:
                self.assertNotIn("telegram-secret-token", json.dumps(payload))
                self.assertNotIn("discord-secret-token", json.dumps(payload))
                self.assertNotIn("discord-webhook-secret", json.dumps(payload))
                self.assertNotIn("https://discord.com/api/webhooks/1/token", json.dumps(payload))
                self.assertNotIn("qq-client-secret", json.dumps(payload))
                self.assertEqual("", payload["telegram"]["bot_token"])
                self.assertTrue(payload["telegram"]["bot_token_configured"])
                self.assertEqual("", payload["discord"]["bot_token"])
                self.assertTrue(payload["discord"]["bot_token_configured"])
                self.assertEqual("", payload["discord"]["webhook_secret"])
                self.assertTrue(payload["discord"]["webhook_secret_configured"])
                self.assertEqual("", payload["discord"]["webhook_url"])
                self.assertTrue(payload["discord"]["webhook_url_configured"])
                self.assertEqual("discord-app-id", payload["discord"]["application_id"])
                self.assertEqual("", payload["qq"]["client_secret"])
                self.assertTrue(payload["qq"]["client_secret_configured"])
                self.assertEqual("socks5://127.0.0.1:1080", payload["telegram"]["proxy"])
                self.assertFalse(payload["telegram"]["drop_pending_updates"])
                self.assertEqual("qq-app-id", payload["qq"]["app_id"])

            stored_text = config_path.read_text(encoding="utf-8")
            for secret in [
                "telegram-secret-token",
                "discord-secret-token",
                "https://discord.com/api/webhooks/1/token",
                "discord-webhook-secret",
                "qq-client-secret",
            ]:
                self.assertNotIn(secret, stored_text)
            secret_path = config_path.with_name("channel_secrets.json")
            self.assertEqual(0o600, stat.S_IMODE(secret_path.stat().st_mode))
            self.assertEqual(
                {
                    "discord.bot_token": "discord-secret-token",
                    "discord.webhook_secret": "discord-webhook-secret",
                    "discord.webhook_url": "https://discord.com/api/webhooks/1/token",
                    "qq.client_secret": "qq-client-secret",
                    "telegram.bot_token": "telegram-secret-token",
                },
                json.loads(secret_path.read_text(encoding="utf-8")),
            )

    def test_channel_activation_failure_is_sanitized_and_not_persisted(self) -> None:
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
                runtime = client.app.state.runtime
                runtime.channel_service._reload_channels = AsyncMock(
                    side_effect=RuntimeError("provider-secret-bearing-error"),
                )
                rejected = client.put(
                    "/api/channels/config",
                    json={"console": {"enabled": True}},
                )
                persisted = client.get("/api/channels/config")

            self.assertEqual(409, rejected.status_code)
            self.assertIn("previous runtime remains active", rejected.json()["detail"])
            self.assertNotIn("provider-secret-bearing-error", rejected.text)
            self.assertEqual(200, persisted.status_code)
            self.assertFalse(persisted.json()["console"]["enabled"])

    def test_channel_config_update_preserves_redacted_gateway_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )

            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "bot_token": "telegram-secret-token",
                    "proxy": "socks5://127.0.0.1:1080",
                    "reply_to_message": True,
                },
                "discord": {
                    "enabled": False,
                    "allow_from": ["discord-user"],
                    "bot_token": "discord-secret-token",
                    "webhook_url": "https://discord.com/api/webhooks/1/token",
                    "webhook_secret": "discord-webhook-secret",
                    "application_id": "discord-app-id",
                    "guild_id": "discord-guild-id",
                },
                "qq": {
                    "enabled": False,
                    "allow_from": ["qq-user"],
                    "app_id": "qq-app-id",
                    "client_secret": "qq-client-secret",
                },
            }

            with TestClient(app) as client:
                client.put("/api/channels/config", json=raw_config)
                redacted = client.get("/api/channels/config").json()
                redacted["telegram"]["proxy"] = "http://proxy.local:8080"
                redacted["telegram"]["drop_pending_updates"] = False
                preserved = client.put("/api/channels/config", json=redacted)

            self.assertEqual(200, preserved.status_code)
            self.assertEqual("", preserved.json()["telegram"]["bot_token"])
            self.assertEqual("", preserved.json()["discord"]["bot_token"])
            self.assertEqual("", preserved.json()["discord"]["webhook_secret"])
            stored_text = config_path.read_text(encoding="utf-8")
            self.assertNotIn("telegram-secret-token", stored_text)
            self.assertNotIn("discord-secret-token", stored_text)
            self.assertIn('"drop_pending_updates": false', stored_text)
            self.assertNotIn("discord-webhook-secret", stored_text)
            self.assertNotIn("qq-client-secret", stored_text)
            self.assertIn("http://proxy.local:8080", stored_text)
            secret_payload = json.loads(
                config_path.with_name("channel_secrets.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                "telegram-secret-token",
                secret_payload["telegram.bot_token"],
            )
            self.assertEqual(
                "discord-secret-token",
                secret_payload["discord.bot_token"],
            )
            self.assertEqual(
                "discord-webhook-secret",
                secret_payload["discord.webhook_secret"],
            )
            self.assertEqual(
                "qq-client-secret",
                secret_payload["qq.client_secret"],
            )

    def test_channel_smoke_checks_validate_config_without_echoing_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )

            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "stage",
                    "bot_token": "telegram-secret-token",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {
                    "enabled": False,
                    "allow_from": ["discord-user"],
                    "mirror_to_stage": True,
                    "stage_session_name": "stage",
                    "bot_token": "discord-secret-token",
                    "webhook_url": "https://discord.com/api/webhooks/1/token",
                    "webhook_secret": "discord-webhook-secret",
                    "application_id": "discord-app-id",
                    "guild_id": "discord-guild-id",
                },
                "qq": {"enabled": False, "allow_from": [], "client_secret": ""},
            }

            with TestClient(app) as client:
                client.put("/api/channels/config", json=raw_config)
                telegram = client.post("/api/channels/telegram/smoke")
                discord = client.post("/api/channels/discord/smoke")
                unknown = client.post("/api/channels/slack/smoke")

            self.assertEqual(200, telegram.status_code)
            self.assertEqual("telegram", telegram.json()["channel"])
            self.assertTrue(telegram.json()["ok"])
            self.assertEqual("configured_disabled", telegram.json()["status"])
            self.assertIn(
                "pending_updates",
                [item["name"] for item in telegram.json()["checks"]],
            )
            self.assertNotIn("telegram-secret-token", json.dumps(telegram.json()))

            self.assertEqual(200, discord.status_code)
            self.assertEqual("discord", discord.json()["channel"])
            self.assertTrue(discord.json()["ok"])
            self.assertEqual("configuration_ready", discord.json()["status"])
            self.assertIn(
                "runtime adapter",
                " ".join(discord.json()["next_steps"]).lower(),
            )
            self.assertNotIn("discord-secret-token", json.dumps(discord.json()))
            self.assertNotIn("discord-webhook-secret", json.dumps(discord.json()))

            self.assertEqual(404, unknown.status_code)

    def test_channel_stage_targets_expose_configured_sessions_without_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )

            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "Telegram Live",
                    "bot_token": "telegram-secret-token",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {
                    "enabled": False,
                    "allow_from": ["discord-user"],
                    "mirror_to_stage": False,
                    "stage_session_name": "Discord Live",
                    "bot_token": "discord-secret-token",
                    "webhook_url": "",
                    "webhook_secret": "discord-webhook-secret",
                    "application_id": "",
                    "guild_id": "",
                },
                "qq": {"enabled": False, "allow_from": [], "client_secret": ""},
            }

            with TestClient(app) as client:
                updated = client.put("/api/channels/config", json=raw_config)
                targets = client.get("/api/channels/stage-targets")

            self.assertEqual(200, updated.status_code)
            self.assertEqual(200, targets.status_code)
            payload = targets.json()
            self.assertEqual(1, len(payload["targets"]))
            self.assertEqual("telegram", payload["targets"][0]["channel"])
            self.assertEqual("Telegram", payload["targets"][0]["label"])
            self.assertEqual("telegram-live", payload["targets"][0]["session_name"])
            self.assertTrue(payload["targets"][0]["configured"])
            self.assertFalse(payload["targets"][0]["enabled"])
            self.assertFalse(payload["targets"][0]["running"])
            self.assertNotIn("telegram-secret-token", json.dumps(payload))
            self.assertNotIn("discord-secret-token", json.dumps(payload))
            self.assertNotIn("discord-webhook-secret", json.dumps(payload))

    def test_discord_webhook_routes_to_bound_session_and_stage(self) -> None:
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

            with patch(
                "echobot.channels.platforms.discord._post_webhook_message",
                return_value=None,
            ):
                with TestClient(app) as client:
                    client.put(
                        "/api/channels/config",
                        json={
                            "discord": {
                                "enabled": True,
                                "allow_from": ["discord-user"],
                                "mirror_to_stage": True,
                                "stage_session_name": "legacy-discord-stage",
                                "webhook_url": "https://discord.example/webhook",
                                "webhook_secret": "discord-secret",
                            },
                        },
                    )
                    client.post(
                        "/api/sessions",
                        json={
                            "name": "ops-room",
                            "channel_type": "discord",
                            "channel_integration_id": "discord",
                        },
                    )
                    accepted = client.post(
                        "/api/channels/discord/webhook",
                        headers={"X-EchoBot-Discord-Secret": "discord-secret"},
                        json={
                            "channel_id": "channel-1",
                            "user_id": "discord-user",
                            "text": "ping",
                        },
                    )
                    detail = _wait_for_session_messages(client, "ops-room", 2)
                    runtime = app.state.runtime
                    history = runtime.stage_event_broker.history("default", "ops-room")

            self.assertEqual(200, accepted.status_code)
            self.assertTrue(accepted.json()["accepted"])
            self.assertEqual(2, len(detail["history"]))
            self.assertEqual("ping", detail["history"][0]["content"])
            self.assertEqual("pong", detail["history"][1]["content"])
            self.assertEqual(["pong"], [item.text for item in history])

    def test_discord_webhook_keeps_external_user_id_out_of_tenant_scope(
        self,
    ) -> None:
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

            configured_secret = "configured-webhook-secret"
            supplied_secret = "supplied-webhook-secret"
            with TestClient(app) as client:
                configured = client.put(
                    "/api/channels/config",
                    json={
                        "discord": {
                            "enabled": True,
                            "allow_from": ["discord-user"],
                            "webhook_secret": configured_secret,
                        },
                    },
                )
                runtime = app.state.runtime
                publish_inbound = AsyncMock()
                runtime.bus.publish_inbound = publish_inbound

                missing_user = client.post(
                    "/api/channels/discord/webhook",
                    headers={"X-EchoBot-Discord-Secret": configured_secret},
                    json={"channel_id": "channel-1", "text": "ping"},
                )
                blank_user = client.post(
                    "/api/channels/discord/webhook",
                    headers={"X-EchoBot-Discord-Secret": configured_secret},
                    json={
                        "channel_id": "channel-1",
                        "user_id": "   ",
                        "text": "ping",
                    },
                )
                invalid_secret = client.post(
                    "/api/channels/discord/webhook",
                    headers={"X-EchoBot-Discord-Secret": supplied_secret},
                    json={
                        "channel_id": "channel-1",
                        "user_id": "discord-user",
                        "text": "ping",
                    },
                )
                accepted = client.post(
                    "/api/channels/discord/webhook",
                    headers={"X-EchoBot-Discord-Secret": configured_secret},
                    json={
                        "channel_id": "channel-1",
                        "user_id": " discord-user ",
                        "text": "ping",
                    },
                )

            self.assertEqual(200, configured.status_code)
            self.assertEqual(422, missing_user.status_code)
            self.assertEqual(422, blank_user.status_code)
            self.assertEqual(401, invalid_secret.status_code)
            error_text = json.dumps(
                [
                    missing_user.json(),
                    blank_user.json(),
                    invalid_secret.json(),
                ]
            )
            self.assertNotIn(configured_secret, error_text)
            self.assertNotIn(supplied_secret, error_text)
            self.assertEqual(200, accepted.status_code)
            self.assertEqual(1, publish_inbound.await_count)
            inbound = publish_inbound.await_args.args[0]
            self.assertIsNone(inbound.address.user_id)
            self.assertEqual("discord-user", inbound.sender_id)
            self.assertEqual("discord-user", inbound.metadata["discord_user_id"])

    def test_local_channel_e2e_test_routes_to_bound_session_and_stage(self) -> None:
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
                client.put(
                    "/api/channels/config",
                    json={
                        "discord": {
                            "enabled": False,
                            "allow_from": ["discord-user"],
                            "mirror_to_stage": True,
                            "stage_session_name": "legacy-discord-stage",
                        },
                    },
                )
                client.post(
                    "/api/sessions",
                    json={
                        "name": "Ops Room",
                        "channel_type": "discord",
                        "channel_integration_id": "discord",
                    },
                )
                rejected = client.post(
                    "/api/channels/discord/local-test-message",
                    json={
                        "chat_id": "channel-1",
                        "sender_id": "other-user",
                        "text": "ping",
                    },
                )
                accepted = client.post(
                    "/api/channels/discord/local-test-message",
                    json={
                        "chat_id": "channel-1",
                        "sender_id": "discord-user",
                        "text": "ping",
                    },
                )
                detail = _wait_for_session_messages(client, "ops-room", 2)
                runtime = app.state.runtime
                history = runtime.stage_event_broker.history("default", "ops-room")

            self.assertEqual(403, rejected.status_code)
            self.assertEqual(200, accepted.status_code)
            self.assertTrue(accepted.json()["accepted"])
            self.assertEqual("discord", accepted.json()["channel"])
            self.assertFalse(accepted.json()["external_delivery"])
            self.assertEqual(2, len(detail["history"]))
            self.assertEqual("ping", detail["history"][0]["content"])
            self.assertEqual("pong", detail["history"][1]["content"])
            self.assertEqual(["pong"], [item.text for item in history])
            self.assertEqual(["discord"], [item.source for item in history])

    def test_channel_smoke_requires_admin_allowlist(self) -> None:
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
                blocked = client.post(
                    "/api/channels/telegram/smoke",
                    headers=user_headers,
                )
                allowed = client.post(
                    "/api/channels/telegram/smoke",
                    headers=admin_headers,
                )

            self.assertEqual(403, blocked.status_code)
            self.assertEqual("Admin access is required", blocked.json()["detail"])
            self.assertEqual(200, allowed.status_code)

    def test_gateway_response_is_mirrored_to_stage_when_channel_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )

            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "front",
                    "bot_token": "telegram-secret-token",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {"enabled": False, "allow_from": []},
                "qq": {"enabled": False, "allow_from": []},
            }

            with TestClient(app) as client:
                client.put("/api/channels/config", json=raw_config)
                runtime = app.state.runtime
                context = runtime.context
                assert context is not None
                outbound = ChannelAddress(
                    channel="telegram",
                    chat_id="12345",
                )
                awaitable = runtime.publish_gateway_stage_event(
                    "telegram__12345__session",
                    SimpleNamespace(
                        address=outbound,
                        text="stage mirror ok",
                        content="stage mirror ok",
                    ),
                )
                asyncio.run(awaitable)
                events = runtime.stage_event_broker.history(
                    "default",
                    "telegram__12345__session",
                )

            self.assertEqual(1, len(events))
            self.assertEqual("assistant_final", events[0].kind)
            self.assertEqual("stage mirror ok", events[0].text)
            self.assertEqual("telegram", events[0].source)
            self.assertEqual("telegram__12345__session", events[0].metadata["gateway_session_name"])

    def test_user_scoped_gateway_stage_event_is_visible_without_trusted_header_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )
            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "front",
                    "bot_token": "telegram-secret-token",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {"enabled": False, "allow_from": []},
                "qq": {"enabled": False, "allow_from": []},
            }

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "false",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "false",
                },
                clear=False,
            ):
                with TestClient(app) as client:
                    client.put("/api/channels/config", json=raw_config)
                    runtime = app.state.runtime
                    user_runtime = asyncio.run(runtime.for_user("viewer@example.com"))
                    outbound = ChannelAddress(
                        channel="telegram",
                        chat_id="12345",
                        user_id="viewer@example.com",
                    )
                    asyncio.run(
                        user_runtime.publish_gateway_stage_event(
                            "front",
                            SimpleNamespace(
                                address=outbound,
                                text="visible local stage",
                                content="visible local stage",
                            ),
                        )
                    )
                    default_events = runtime.stage_event_broker.history(
                        "default",
                        "front",
                    )
                    scoped_events = runtime.stage_event_broker.history(
                        user_storage_key("viewer@example.com"),
                        "front",
                    )

            self.assertEqual(1, len(default_events))
            self.assertEqual(1, len(scoped_events))
            self.assertEqual("visible local stage", default_events[0].text)
            self.assertEqual("visible local stage", scoped_events[0].text)

    def test_user_scoped_gateway_stage_event_stays_scoped_when_trusted_header_mode_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=config_path,
                context_builder=build_test_context,
            )
            raw_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "front",
                    "bot_token": "telegram-secret-token",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {"enabled": False, "allow_from": []},
                "qq": {"enabled": False, "allow_from": []},
            }

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                },
                clear=False,
            ):
                with TestClient(app) as client:
                    client.put("/api/channels/config", json=raw_config)
                    runtime = app.state.runtime
                    user_runtime = asyncio.run(runtime.for_user("viewer@example.com"))
                    outbound = ChannelAddress(
                        channel="telegram",
                        chat_id="12345",
                        user_id="viewer@example.com",
                    )
                    asyncio.run(
                        user_runtime.publish_gateway_stage_event(
                            "front",
                            SimpleNamespace(
                                address=outbound,
                                text="scoped only",
                                content="scoped only",
                            ),
                        )
                    )
                    default_events = runtime.stage_event_broker.history(
                        "default",
                        "front",
                    )
                    scoped_events = runtime.stage_event_broker.history(
                        user_storage_key("viewer@example.com"),
                        "front",
                    )

            self.assertEqual([], default_events)
            self.assertEqual(1, len(scoped_events))
            self.assertEqual("scoped only", scoped_events[0].text)

    def test_trusted_user_header_is_required_when_enabled(self) -> None:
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

            with TestClient(app) as client:
                readiness = client.get("/healthz")
                missing = client.get("/api/health")
                invalid = client.get(
                    "/api/health",
                    headers={DEFAULT_TRUSTED_USER_HEADER: "alpha/../beta"},
                )
                authorized = client.get(
                    "/api/health",
                    headers={DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"},
                )

            self.assertEqual(200, readiness.status_code)
            self.assertEqual({"status": "ok"}, readiness.json())
            self.assertEqual(401, missing.status_code)
            self.assertEqual("Trusted user header is required", missing.json()["detail"])
            self.assertEqual(401, invalid.status_code)
            self.assertEqual("Trusted user header is invalid", invalid.json()["detail"])
            self.assertEqual(200, authorized.status_code)
            self.assertEqual("alpha@example.test", authorized.json()["trusted_user"])
            self.assertNotIn("workspace_name", authorized.json())
            self.assertNotIn("channels", authorized.json())
            self.assertNotIn("bus", authorized.json())
            self.assertEqual("user", authorized.json()["storage_scope"])
            self.assertNotIn("workspace", authorized.json())
            self.assertNotIn("storage_root", authorized.json())

    def test_readiness_endpoint_fails_when_runtime_is_unavailable(self) -> None:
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

            with patch.object(
                AppRuntime,
                "readiness_snapshot",
                new=AsyncMock(side_effect=RuntimeError("runtime unavailable")),
            ):
                with TestClient(app) as client:
                    response = client.get("/healthz")

            self.assertEqual(503, response.status_code)
            self.assertEqual({"status": "unavailable"}, response.json())
