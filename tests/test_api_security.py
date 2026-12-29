from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot import ToolCall
from echobot.app import create_app
from echobot.app.auth import (
    DEFAULT_TRUSTED_ASSERTION_HEADER,
    DEFAULT_TRUSTED_USER_HEADER,
    user_storage_root,
)
from echobot.app.web_pages import WEB_PAGE_ROUTES
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_test_asr_service,
    build_test_context,
    build_test_tts_service,
    make_test_access_assertion,
)


class SecurityApiTests(unittest.TestCase):
    def test_non_admin_chat_defaults_to_chat_only_even_if_session_is_privileged(self) -> None:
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
                created = client.post(
                    "/api/sessions",
                    headers=user_headers,
                    json={"name": "shared-name", "route_mode": "chat_only"},
                )
                user_runtime = asyncio.run(
                    app.state.runtime.for_user("user@example.test")
                )
                stored_session = user_runtime.context.session_store.load_session(
                    "shared-name"
                )
                stored_session.metadata["route_mode"] = "force_agent"
                user_runtime.context.session_store.save_session(stored_session)
                reply = client.post(
                    "/api/chat",
                    headers=user_headers,
                    json={
                        "session_name": "shared-name",
                        "prompt": "ping",
                    },
                )

            self.assertEqual(200, created.status_code)
            self.assertEqual(200, reply.status_code)
            self.assertTrue(reply.json()["completed"])
            self.assertFalse(reply.json()["delegated"])
            self.assertEqual("pong", reply.json()["response"])

    def test_trusted_user_agent_tools_use_a_private_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            (workspace / "owner-secret.txt").write_text(
                "must not be readable by tenant tools",
                encoding="utf-8",
            )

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
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            user_id = "user@example.test"
            user_headers = {DEFAULT_TRUSTED_USER_HEADER: user_id}
            expected_storage_root = user_storage_root(workspace, user_id).resolve()
            expected_tool_workspace = (expected_storage_root / "workspace").resolve()

            with TestClient(app) as client:
                health = client.get("/api/health", headers=user_headers)
                uploaded = client.post(
                    "/api/attachments/files",
                    headers=user_headers,
                    files={"file": ("tenant.txt", b"tenant upload", "text/plain")},
                )
                user_runtime = asyncio.run(app.state.runtime.for_user(user_id))
                materialized_content = (
                    user_runtime.context.attachment_store.file_attachment_message_content(
                        uploaded.json()["attachment_id"],
                        workspace=user_runtime.context.tool_workspace,
                    )
                )
                registry = user_runtime.context.tool_registry_factory("default", False)
                read_result = asyncio.run(
                    registry.execute(
                        ToolCall(
                            id="read-owner-secret",
                            name="read_text_file",
                            arguments=json.dumps({"path": "owner-secret.txt"}),
                        )
                    )
                )
                write_result = asyncio.run(
                    registry.execute(
                        ToolCall(
                            id="write-tenant-note",
                            name="write_text_file",
                            arguments=json.dumps(
                                {"path": "tenant-note.txt", "content": "tenant data"}
                            ),
                        )
                    )
                )

            self.assertEqual(200, health.status_code)
            self.assertEqual(200, uploaded.status_code)
            self.assertEqual(expected_tool_workspace, user_runtime.context.tool_workspace)
            stored_upload = workspace / uploaded.json()["workspace_path"]
            self.assertTrue(stored_upload.is_file())
            self.assertTrue(stored_upload.resolve().is_relative_to(expected_storage_root))
            materialized_upload = (
                expected_tool_workspace / materialized_content["workspace_path"]
            )
            self.assertTrue(materialized_upload.is_file())
            self.assertEqual(b"tenant upload", materialized_upload.read_bytes())
            self.assertIn("File does not exist", read_result.content)
            self.assertIn('"status": "approval_required"', write_result.content)
            self.assertFalse((expected_tool_workspace / "tenant-note.txt").exists())
            self.assertFalse((workspace / "tenant-note.txt").exists())

    def test_trusted_user_channel_config_uses_owner_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            config_path = workspace / ".echobot" / "channels.json"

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
                    channel_config_path=config_path,
                    context_builder=build_test_context,
                )

            admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}
            user_headers = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            raw_config = {
                "telegram": {
                    "enabled": False,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "front",
                    "bot_token": "owner-telegram-secret",
                },
            }

            with TestClient(app) as client:
                updated = client.put(
                    "/api/channels/config",
                    headers=admin_headers,
                    json=raw_config,
                )
                denied_readonly = client.get(
                    "/api/channels/config",
                    headers=user_headers,
                )
                denied_integrations = client.get(
                    "/api/channel-integrations",
                    headers=user_headers,
                )
                readonly = client.get("/api/channels/config", headers=admin_headers)
                integrations = client.get(
                    "/api/channel-integrations",
                    headers=admin_headers,
                )
                smoke = client.post(
                    "/api/channel-integrations/telegram/smoke",
                    headers=admin_headers,
                )
                user_runtime = asyncio.run(app.state.runtime.for_user("user@example.test"))

            self.assertEqual(200, updated.status_code)
            self.assertEqual(403, denied_readonly.status_code)
            self.assertEqual(403, denied_integrations.status_code)
            self.assertEqual(200, readonly.status_code)
            self.assertEqual(200, integrations.status_code)
            self.assertEqual(200, smoke.status_code)
            self.assertFalse(hasattr(user_runtime, "channel_service"))
            self.assertFalse((user_runtime.storage_root / "channels.json").exists())
            readonly_text = json.dumps(readonly.json())
            integrations_text = json.dumps(integrations.json())
            self.assertNotIn("owner-telegram-secret", readonly_text)
            self.assertNotIn("owner-telegram-secret", integrations_text)
            self.assertTrue(readonly.json()["telegram"]["bot_token_configured"])
            telegram_integration = next(
                item
                for item in integrations.json()["integrations"]
                if item["id"] == "telegram"
            )
            self.assertTrue(telegram_integration["configured"])
            self.assertEqual("front", telegram_integration["stage_session_name"])

    def test_trusted_admin_local_channel_test_uses_owner_gateway_bus(self) -> None:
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

            with TestClient(app) as client:
                client.put(
                    "/api/channels/config",
                    headers=admin_headers,
                    json={
                        "discord": {
                            "enabled": False,
                            "allow_from": ["discord-user"],
                            "mirror_to_stage": True,
                            "stage_session_name": "ops-room",
                        },
                    },
                )
                accepted = client.post(
                    "/api/channels/discord/local-test-message",
                    headers=admin_headers,
                    json={
                        "chat_id": "channel-1",
                        "sender_id": "discord-user",
                        "text": "ping",
                    },
                )

            self.assertEqual(200, accepted.status_code)
            self.assertTrue(accepted.json()["accepted"])
            self.assertEqual("discord", accepted.json()["channel"])

    def test_trusted_user_header_protects_product_routes_and_api_docs(self) -> None:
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

            protected_routes = [
                "/stage?session_name=demo",
                "/console",
                "/messenger",
                "/guide",
                "/admin",
                "/admin/guide",
                "/admin/structure",
                "/admin/deployment",
                "/admin/channels",
                "/admin/characters",
                "/admin/openwebui",
                "/admin/models",
                "/admin/voice-models",
                "/admin/live2d",
                "/docs",
                "/redoc",
                "/openapi.json",
                "/api/deployment/status",
            ]
            headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}

            with TestClient(app) as client:
                missing = [client.get(path) for path in protected_routes]
                authorized = [client.get(path, headers=headers) for path in protected_routes]

            self.assertTrue(all(response.status_code == 401 for response in missing))
            self.assertTrue(all(response.status_code == 200 for response in authorized))
            authorized_by_path = dict(zip(protected_routes, authorized, strict=True))
            self.assertIn(
                'id="stage-root"',
                authorized_by_path["/stage?session_name=demo"].text,
            )
            self.assertIn("data-language-switcher", authorized_by_path["/console"].text)
            page_roots = {
                "/messenger": "messenger-root",
                "/guide": "guide-root",
                "/admin": "admin-root",
                "/admin/guide": "guide-root",
                "/admin/structure": "structure-root",
                "/admin/deployment": "deployment-root",
                "/admin/channels": "channels-root",
                "/admin/characters": "characters-root",
                "/admin/openwebui": "openwebui-root",
                "/admin/models": "models-root",
                "/admin/voice-models": "voice-models-root",
                "/admin/live2d": "live2d-root",
            }
            for path, root_id in page_roots.items():
                self.assertIn(f'id="{root_id}"', authorized_by_path[path].text)
            for path in ("/stage?session_name=demo", "/console", *page_roots):
                self.assertIn(
                    "data-display-mode-switcher",
                    authorized_by_path[path].text,
                )

    def test_trusted_access_assertion_must_match_the_forwarded_user(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_TRUSTED_USER_ASSERTION_REQUIRED": "true",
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

            user_id = "alpha@example.test"
            base_headers = {DEFAULT_TRUSTED_USER_HEADER: user_id}
            valid_headers = {
                **base_headers,
                DEFAULT_TRUSTED_ASSERTION_HEADER: make_test_access_assertion(user_id),
            }
            mismatched_headers = {
                **base_headers,
                DEFAULT_TRUSTED_ASSERTION_HEADER: make_test_access_assertion(
                    "beta@example.test",
                ),
            }

            with TestClient(app) as client:
                missing_assertion = client.get("/api/health", headers=base_headers)
                mismatch = client.get("/api/health", headers=mismatched_headers)
                accepted = client.get("/api/health", headers=valid_headers)

            self.assertEqual(401, missing_assertion.status_code)
            self.assertEqual(401, mismatch.status_code)
            self.assertEqual(200, accepted.status_code)

    def test_trusted_operator_has_console_access_without_admin_access(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
                    "ECHOBOT_OPERATOR_ALLOWLIST": "operator@example.test",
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

            user_headers = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            operator_headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
            admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}
            operator_pages = ["/web", "/console"]
            admin_pages = [
                "/admin",
                "/admin/guide",
                "/admin/structure",
                "/admin/deployment",
                "/admin/sessions",
                "/admin/channels",
                "/admin/characters",
                "/admin/openwebui",
                "/admin/models",
                "/admin/voice-models",
                "/admin/live2d",
            ]
            owner_global_reads = [
                "/api/cron/status",
                "/api/cron/jobs",
                "/api/channels/definitions",
                "/api/channels/config",
                "/api/channels/status",
                "/api/character-profiles",
                "/api/model-profiles",
                "/api/model-profiles/role-bindings",
                "/api/llm-models",
                "/api/voice-models",
                "/api/live2d-models",
                "/api/channel-integrations",
                "/api/openwebui/status",
                "/api/deployment/status",
                "/api/heartbeat",
            ]

            with TestClient(app) as client:
                user_operator_pages = [
                    client.get(path, headers=user_headers)
                    for path in operator_pages
                ]
                operator_page_responses = [
                    client.get(path, headers=operator_headers)
                    for path in operator_pages
                ]
                operator_admin_pages = [
                    client.get(path, headers=operator_headers)
                    for path in admin_pages
                ]
                read_responses = [
                    client.get(path, headers=operator_headers)
                    for path in owner_global_reads
                ]
                admin_read_responses = [
                    client.get(path, headers=admin_headers)
                    for path in owner_global_reads
                ]
                user_role_reads = [
                    client.get("/api/roles", headers=user_headers),
                    client.get("/api/roles/default", headers=user_headers),
                ]
                operator_role_reads = [
                    client.get("/api/roles", headers=operator_headers),
                    client.get("/api/roles/default", headers=operator_headers),
                ]
                background_upload = client.post(
                    "/api/web/stage/backgrounds",
                    headers=operator_headers,
                    files={"image": ("stage.png", b"image", "image/png")},
                )
                asr_provider = client.patch(
                    "/api/web/asr/provider",
                    headers=operator_headers,
                    json={"provider": "fake-asr"},
                )
                global_runtime = client.patch(
                    "/api/web/runtime",
                    headers=operator_headers,
                    json={"file_write_enabled": True},
                )
                operator_config = client.get(
                    "/api/web/config",
                    headers=operator_headers,
                )
                admin_config = client.get(
                    "/api/web/config",
                    headers=admin_headers,
                )
                operator_runtime_context = client.get(
                    "/api/sessions/default/runtime-context",
                    headers=operator_headers,
                )
                admin_runtime_context = client.get(
                    "/api/sessions/default/runtime-context",
                    headers=admin_headers,
                )
                user_health = client.get("/api/health", headers=user_headers)
                operator_health = client.get("/api/health", headers=operator_headers)
                admin_health = client.get("/api/health", headers=admin_headers)
                messenger = client.get("/messenger", headers=user_headers)
                stage = client.get("/stage", headers=user_headers)

            self.assertTrue(all(response.status_code == 403 for response in user_operator_pages))
            self.assertTrue(all(response.status_code == 200 for response in operator_page_responses))
            self.assertTrue(all(response.status_code == 403 for response in operator_admin_pages))
            self.assertTrue(all(response.status_code == 403 for response in read_responses))
            self.assertTrue(all(response.status_code == 200 for response in admin_read_responses))
            self.assertTrue(all(response.status_code == 403 for response in user_role_reads))
            self.assertTrue(all(response.status_code == 200 for response in operator_role_reads))
            self.assertEqual(403, background_upload.status_code)
            self.assertEqual(403, asr_provider.status_code)
            self.assertEqual(403, global_runtime.status_code)
            self.assertEqual(
                {
                    "role": "operator",
                    "can_access_console": True,
                    "can_manage_admin": False,
                    "can_use_agent": True,
                },
                operator_config.json()["access"],
            )
            self.assertEqual("admin", admin_config.json()["access"]["role"])
            operator_profile = operator_config.json()["model_profiles"]["profiles"][0]
            admin_profile = admin_config.json()["model_profiles"]["profiles"][0]
            self.assertEqual("", operator_profile["chat"]["base_url"])
            self.assertFalse(operator_profile["chat"]["api_key_configured"])
            self.assertEqual("", operator_profile["chat"]["api_key_source"])
            self.assertIsNone(operator_config.json()["runtime"])
            for provider in (
                operator_config.json()["asr"]["asr_providers"]
                + operator_config.json()["asr"]["vad_providers"]
            ):
                self.assertEqual("", provider["resource_directory"])
                self.assertEqual("", provider["detail"])
            self.assertIn("base_url", admin_profile["chat"])
            self.assertIsNotNone(admin_config.json()["runtime"])
            self.assertEqual(200, operator_runtime_context.status_code)
            self.assertEqual(
                "",
                operator_runtime_context.json()["llm_model"]["base_url"],
            )
            self.assertFalse(
                operator_runtime_context.json()["llm_model"]["api_key_configured"],
            )
            self.assertEqual(
                "",
                operator_runtime_context.json()["llm_model"]["api_key_source"],
            )
            self.assertEqual(200, admin_runtime_context.status_code)
            self.assertIsNotNone(admin_runtime_context.json()["llm_model"])
            self.assertEqual(200, user_health.status_code)
            self.assertEqual(200, operator_health.status_code)
            self.assertEqual(200, admin_health.status_code)
            for response in (user_health, operator_health):
                self.assertNotIn("workspace_name", response.json())
                self.assertNotIn("channels", response.json())
                self.assertNotIn("bus", response.json())
            self.assertIn("workspace_name", admin_health.json())
            self.assertIn("channels", admin_health.json())
            self.assertIn("bus", admin_health.json())
            self.assertEqual(200, messenger.status_code)
            self.assertEqual(200, stage.status_code)

    def test_operator_can_apply_session_overrides_but_not_agent_routes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
                    "ECHOBOT_OPERATOR_ALLOWLIST": "operator@example.test",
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
            operator_headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
            admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}
            chat_only_override = {
                "role_name": "default",
                "route_mode": "chat_only",
                "stage": {
                    "background": {
                        "key": "default",
                        "url": "",
                        "kind": "none",
                    },
                },
            }

            with TestClient(app) as client:
                client.get("/api/sessions/current", headers=operator_headers)
                client.get("/api/sessions/current", headers=admin_headers)
                user_override = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=user_headers,
                    json=chat_only_override,
                )
                operator_override = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=operator_headers,
                    json=chat_only_override,
                )
                operator_role = client.put(
                    "/api/sessions/default/role",
                    headers=operator_headers,
                    json={"role_name": "default"},
                )
                operator_agent_override = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=operator_headers,
                    json={"route_mode": "force_agent"},
                )
                operator_provider_override = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=operator_headers,
                    json={
                        "route_mode": "chat_only",
                        "tts": {
                            "provider": "openai-compatible",
                            "base_url": "https://operator.example/v1",
                        },
                    },
                )
                operator_external_background = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=operator_headers,
                    json={
                        "route_mode": "chat_only",
                        "stage": {
                            "background": {
                                "key": "external",
                                "url": "https://operator.example/stage.png",
                                "kind": "external",
                            },
                        },
                    },
                )
                admin_agent_override = client.put(
                    "/api/sessions/default/runtime-overrides",
                    headers=admin_headers,
                    json={"route_mode": "force_agent"},
                )

            self.assertEqual(403, user_override.status_code)
            self.assertEqual(200, operator_override.status_code)
            self.assertEqual(200, operator_role.status_code)
            self.assertEqual(403, operator_agent_override.status_code)
            self.assertEqual(403, operator_provider_override.status_code)
            self.assertEqual(403, operator_external_background.status_code)
            self.assertEqual(200, admin_agent_override.status_code)

    def test_trusted_user_mode_without_admin_allowlist_fails_closed_for_admin(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "",
                    "ECHOBOT_ADMIN_USERS": "",
                    "ECHOBOT_ADMIN_REQUIRED": "false",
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

            headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
            with TestClient(app) as client:
                console = client.get("/console", headers=headers)
                mutation = client.patch(
                    "/api/web/runtime",
                    headers=headers,
                    json={"file_write_enabled": True},
                )

            self.assertEqual(403, console.status_code)
            self.assertEqual(403, mutation.status_code)

    def test_cross_site_browser_mutations_are_rejected(self) -> None:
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
                cross_origin = client.post(
                    "/api/sessions",
                    headers={"Origin": "https://attacker.example"},
                    json={"name": "blocked"},
                )
                cross_site_fetch = client.post(
                    "/api/sessions",
                    headers={"Sec-Fetch-Site": "cross-site"},
                    json={"name": "blocked-fetch"},
                )
                same_origin = client.post(
                    "/api/sessions",
                    headers={"Origin": "http://testserver"},
                    json={"name": "allowed"},
                )

            self.assertEqual(403, cross_origin.status_code)
            self.assertEqual(403, cross_site_fetch.status_code)
            self.assertNotEqual(403, same_origin.status_code)

    def test_expensive_text_inputs_have_application_limits(self) -> None:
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
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                oversized_chat = client.post(
                    "/api/chat",
                    json={"session_name": "default", "prompt": "x" * 65537},
                )
                oversized_tts = client.post(
                    "/api/web/tts",
                    json={"text": "x" * 8193},
                )

            self.assertEqual(422, oversized_chat.status_code)
            self.assertEqual(422, oversized_tts.status_code)

    def test_web_page_route_registry_serves_known_shells(self) -> None:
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

            expected_markers = {
                "/web": 'class="page-shell"',
                "/console": 'class="page-shell"',
                "/stage": 'id="stage-root"',
                "/messenger": 'id="messenger-root"',
                "/guide": 'id="guide-root"',
                "/admin": 'id="admin-root"',
                "/admin/guide": 'id="guide-root"',
                "/admin/structure": 'id="structure-root"',
                "/admin/deployment": 'id="deployment-root"',
                "/admin/sessions": 'id="sessions-root"',
                "/admin/channels": 'id="channels-root"',
                "/admin/characters": 'id="characters-root"',
                "/admin/openwebui": 'id="openwebui-root"',
                "/admin/models": 'id="models-root"',
                "/admin/voice-models": 'id="voice-models-root"',
                "/admin/live2d": 'id="live2d-root"',
            }

            with TestClient(app) as client:
                route_paths = [route.path for route in WEB_PAGE_ROUTES]
                responses = {
                    path: client.get(path)
                    for path in route_paths
                }

            self.assertEqual(list(expected_markers), route_paths)
            self.assertTrue(
                all(response.status_code == 200 for response in responses.values()),
            )
            for path, marker in expected_markers.items():
                self.assertIn(marker, responses[path].text)

    def test_deployment_status_is_read_only_and_reports_safe_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            workflow_path = workspace / ".github" / "workflows" / "ci.yml"
            workflow_path.parent.mkdir(parents=True, exist_ok=True)
            workflow_path.write_text(
                "\n".join(
                    [
                        "name: CI",
                        "jobs:",
                        "  tests:",
                        "    steps:",
                        "      - uses: actions/checkout@v6",
                        "      - uses: actions/setup-python@v6",
                    ],
                ),
                encoding="utf-8",
            )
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
                response = client.get("/api/deployment/status")

            self.assertEqual(200, response.status_code)
            payload = response.json()
            self.assertEqual("ok", payload["local"]["health"])
            self.assertEqual(workspace.name, payload["local"]["workspace_name"])
            self.assertNotIn("workspace", payload["local"])
            self.assertIn("cloudflare", payload)
            self.assertIn("github_actions", payload)
            self.assertTrue(payload["github_actions"]["node24_ready"])
            self.assertFalse(payload["simple_deploy"]["enabled"])
            self.assertIn("hostname", payload["simple_deploy"]["future_inputs"])
            self.assertIn("next_step_keys", payload["cloudflare"])
            self.assertEqual(
                "deployment.readiness.localEchoBot",
                payload["readiness"][0]["name_key"],
            )
            self.assertTrue(
                any("cloudflared tunnel login" in command for command in payload["commands"]),
            )
