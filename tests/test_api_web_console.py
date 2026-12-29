from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.runtime.bootstrap import RuntimeOptions
from echobot.runtime.settings import DEFAULT_SHELL_SAFETY_MODE

from app_api_fixtures import (
    build_test_asr_service,
    build_test_context,
    build_test_tts_service,
    write_test_live2d_model,
    write_test_vtube_live2d_model,
)


class WebConsoleApiTests(unittest.TestCase):
    def test_web_console_routes_expose_static_ui_and_live2d_assets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_live2d_model(workspace)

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
                page = client.get("/web")
                config = client.get("/api/web/config")

                self.assertEqual(200, page.status_code)
                self.assertIn('id="model-select"', page.text)
                self.assertIn('id="session-sidebar-toggle"', page.text)
                self.assertIn('id="page-resizer"', page.text)
                self.assertIn('id="session-list"', page.text)
                self.assertIn('id="record-button"', page.text)
                self.assertIn('id="always-listen-checkbox"', page.text)
                self.assertIn('id="role-select"', page.text)
                self.assertIn('id="stop-agent-button"', page.text)
                self.assertNotIn('id="session-create-button"', page.text)
                self.assertNotIn('id="role-editor"', page.text)
                self.assertIn('id="tts-provider-select"', page.text)
                self.assertIn('id="asr-provider-select"', page.text)
                self.assertIn('id="route-mode-select"', page.text)
                self.assertIn('class="console-admin-handoff"', page.text)
                self.assertIn('id="console-advanced-overrides-panel"', page.text)
                self.assertIn('href="/admin/sessions"', page.text)
                self.assertIn('href="/admin/characters"', page.text)
                self.assertIn('href="/admin/models"', page.text)
                self.assertIn('href="/admin/voice-models"', page.text)
                self.assertIn('href="/admin/live2d"', page.text)
                self.assertIn('id="runtime-panel"', page.text)
                self.assertIn('id="runtime-reset-button"', page.text)
                self.assertIn('id="delegated-ack-checkbox"', page.text)
                self.assertIn('id="shell-safety-mode-select"', page.text)
                self.assertIn('id="file-write-enabled-checkbox"', page.text)
                self.assertIn('id="cron-mutation-enabled-checkbox"', page.text)
                self.assertIn('id="web-private-network-enabled-checkbox"', page.text)
                self.assertIn('id="heartbeat-panel"', page.text)
                self.assertIn('id="heartbeat-input"', page.text)
                self.assertIn('id="heartbeat-save-button"', page.text)
                self.assertIn('id="agent-trace-panel"', page.text)
                self.assertIn('id="agent-trace-events"', page.text)
                self.assertIn('id="live2d-panel"', page.text)
                self.assertIn('id="live2d-drawer"', page.text)
                self.assertIn('id="live2d-drawer-toggle"', page.text)
                self.assertIn('id="live2d-hotkeys-checkbox"', page.text)
                self.assertIn('id="live2d-upload-button"', page.text)
                self.assertIn('id="live2d-upload-input"', page.text)
                self.assertIn('id="stage-background-select"', page.text)
                self.assertIn('id="stage-background-upload-button"', page.text)
                self.assertIn('id="stage-background-position-x-input"', page.text)
                self.assertIn('id="stage-background-position-y-input"', page.text)
                self.assertIn('id="stage-background-scale-input"', page.text)
                self.assertIn('id="stage-background-transform-reset-button"', page.text)
                self.assertIn('id="stage-effects-particles-enabled-checkbox"', page.text)
                self.assertIn('id="stage-effects-particle-density-input"', page.text)
                self.assertIn('id="stage-effects-particle-opacity-input"', page.text)
                self.assertIn('id="stage-effects-particle-size-input"', page.text)
                self.assertIn('id="stage-effects-particle-speed-input"', page.text)
                self.assertIn('id="window-file-drop-overlay"', page.text)
                self.assertIn('id="message-image-dialog"', page.text)
                self.assertIn('id="message-image-dialog-image"', page.text)
                self.assertNotIn('id="message-image-dialog-link"', page.text)
                self.assertIn("EchoBot Web Console", page.text)
                self.assertIn('data-i18n-key="console.heartbeatJobs"', page.text)
                self.assertIn("HEARTBEAT Jobs", page.text)
                self.assertIn('data-i18n-key="console.cronJobs"', page.text)
                self.assertIn("CRON Jobs", page.text)

                self.assertEqual(200, config.status_code)
                payload = config.json()
                self.assertEqual("default", payload["session_name"])
                self.assertEqual("auto", payload["route_mode"])
                self.assertTrue(payload["runtime"]["delegated_ack_enabled"])
                self.assertEqual(
                    DEFAULT_SHELL_SAFETY_MODE,
                    payload["runtime"]["shell_safety_mode"],
                )
                self.assertTrue(payload["runtime"]["file_write_enabled"])
                self.assertTrue(payload["runtime"]["cron_mutation_enabled"])
                self.assertFalse(payload["runtime"]["web_private_network_enabled"])
                self.assertEqual("default", payload["stage"]["default_background_key"])
                self.assertEqual("default", payload["stage"]["backgrounds"][0]["key"])
                self.assertEqual("不使用背景", payload["stage"]["backgrounds"][0]["label"])
                builtin_background = next(
                    (
                        item
                        for item in payload["stage"]["backgrounds"]
                        if item["kind"] == "builtin"
                    ),
                    None,
                )
                self.assertIsNotNone(builtin_background)
                self.assertTrue(payload["asr"]["available"])
                self.assertEqual("ready", payload["asr"]["state"])
                self.assertEqual(16000, payload["asr"]["sample_rate"])
                self.assertEqual("fake-asr", payload["asr"]["selected_asr_provider"])
                self.assertTrue(
                    any(item["name"] == "backup-asr" for item in payload["asr"]["asr_providers"])
                )
                self.assertEqual("edge", payload["tts"]["default_provider"])
                self.assertEqual("zh-CN-XiaoxiaoNeural", payload["tts"]["default_voices"]["edge"])
                self.assertEqual("zf_001", payload["tts"]["default_voices"]["kokoro"])
                self.assertTrue(
                    any(item["name"] == "kokoro" for item in payload["tts"]["providers"])
                )
                self.assertTrue(payload["live2d"]["available"])
                self.assertEqual("workspace", payload["live2d"]["source"])
                self.assertEqual("兔兔 ", payload["live2d"]["model_name"])
                self.assertIn("ParamMouthOpenY", payload["live2d"]["lip_sync_parameter_ids"])
                self.assertEqual("ParamMouthForm", payload["live2d"]["mouth_form_parameter_id"])
                self.assertIn("%E5%85%94%E5%85%94", payload["live2d"]["model_url"])
                self.assertTrue(payload["live2d"]["selection_key"].startswith("workspace:"))
                self.assertTrue(
                    any(
                        item["source"] == "workspace"
                        and item["directory_name"] == "兔兔"
                        for item in payload["live2d"]["models"]
                    )
                )
                self.assertTrue(
                    any(item["source"] == "builtin" for item in payload["live2d"]["models"])
                )

                model_response = client.get(payload["live2d"]["model_url"])
                builtin_background_response = client.get(builtin_background["url"])
                texture_response = client.get(
                    "/api/web/live2d/workspace/%E5%85%94%E5%85%94/%E5%85%94%E5%85%94%20.4096/texture_00.png",
                )

                self.assertEqual(200, model_response.status_code)
                self.assertEqual(200, builtin_background_response.status_code)
                self.assertGreater(len(builtin_background_response.content), 0)
                self.assertEqual(200, texture_response.status_code)
                self.assertIn("DisplayInfo", model_response.text)

    def test_web_console_runtime_toggle_updates_config_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            settings_path = workspace / ".echobot" / "runtime_settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps(
                    {
                        "delegated_ack_enabled": True,
                        "shell_safety_mode": "danger-full-access",
                        "file_write_enabled": True,
                        "cron_mutation_enabled": True,
                        "web_private_network_enabled": False,
                        "future_setting": "keep-me",
                    },
                    ensure_ascii=False,
                )
                + "\n",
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
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                updated = client.patch(
                    "/api/web/runtime",
                    json={
                        "delegated_ack_enabled": False,
                        "shell_safety_mode": "read-only",
                        "file_write_enabled": False,
                        "cron_mutation_enabled": False,
                        "web_private_network_enabled": True,
                    },
                )
                config = client.get("/api/web/config")

            self.assertEqual(200, updated.status_code)
            self.assertFalse(updated.json()["delegated_ack_enabled"])
            self.assertEqual("read-only", updated.json()["shell_safety_mode"])
            self.assertFalse(updated.json()["file_write_enabled"])
            self.assertFalse(updated.json()["cron_mutation_enabled"])
            self.assertTrue(updated.json()["web_private_network_enabled"])
            self.assertEqual(200, config.status_code)
            self.assertFalse(config.json()["runtime"]["delegated_ack_enabled"])
            self.assertEqual("read-only", config.json()["runtime"]["shell_safety_mode"])
            self.assertFalse(config.json()["runtime"]["file_write_enabled"])
            self.assertFalse(config.json()["runtime"]["cron_mutation_enabled"])
            self.assertTrue(config.json()["runtime"]["web_private_network_enabled"])

            self.assertTrue(settings_path.exists())
            settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "delegated_ack_enabled": False,
                    "shell_safety_mode": "read-only",
                    "file_write_enabled": False,
                    "cron_mutation_enabled": False,
                    "web_private_network_enabled": True,
                    "future_setting": "keep-me",
                },
                settings_payload,
            )

            restarted_app = create_app(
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

            with TestClient(restarted_app) as client:
                restarted_config = client.get("/api/web/config")

            self.assertEqual(200, restarted_config.status_code)
            self.assertFalse(restarted_config.json()["runtime"]["delegated_ack_enabled"])
            self.assertEqual(
                "read-only",
                restarted_config.json()["runtime"]["shell_safety_mode"],
            )
            self.assertFalse(restarted_config.json()["runtime"]["file_write_enabled"])
            self.assertFalse(restarted_config.json()["runtime"]["cron_mutation_enabled"])
            self.assertTrue(restarted_config.json()["runtime"]["web_private_network_enabled"])

    def test_web_console_runtime_patch_updates_only_requested_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            settings_path = workspace / ".echobot" / "runtime_settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps(
                    {
                        "delegated_ack_enabled": False,
                        "shell_safety_mode": "read-only",
                        "file_write_enabled": True,
                        "cron_mutation_enabled": False,
                        "web_private_network_enabled": True,
                        "future_setting": "keep-me",
                    },
                    ensure_ascii=False,
                )
                + "\n",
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
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                updated = client.patch(
                    "/api/web/runtime",
                    json={"file_write_enabled": False},
                )
                config = client.get("/api/web/config")

            self.assertEqual(200, updated.status_code)
            self.assertFalse(updated.json()["delegated_ack_enabled"])
            self.assertEqual("read-only", updated.json()["shell_safety_mode"])
            self.assertFalse(updated.json()["file_write_enabled"])
            self.assertFalse(updated.json()["cron_mutation_enabled"])
            self.assertTrue(updated.json()["web_private_network_enabled"])

            self.assertEqual(200, config.status_code)
            self.assertFalse(config.json()["runtime"]["delegated_ack_enabled"])
            self.assertEqual("read-only", config.json()["runtime"]["shell_safety_mode"])
            self.assertFalse(config.json()["runtime"]["file_write_enabled"])
            self.assertFalse(config.json()["runtime"]["cron_mutation_enabled"])
            self.assertTrue(config.json()["runtime"]["web_private_network_enabled"])

            settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "delegated_ack_enabled": False,
                    "shell_safety_mode": "read-only",
                    "file_write_enabled": False,
                    "cron_mutation_enabled": False,
                    "web_private_network_enabled": True,
                    "future_setting": "keep-me",
                },
                settings_payload,
            )

    def test_web_console_runtime_reset_clears_overrides_and_restores_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            settings_path = workspace / ".echobot" / "runtime_settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps(
                    {
                        "delegated_ack_enabled": True,
                        "shell_safety_mode": "read-only",
                        "file_write_enabled": False,
                        "cron_mutation_enabled": False,
                        "web_private_network_enabled": True,
                        "future_setting": "keep-me",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            runtime_options = RuntimeOptions(
                workspace=workspace,
                delegated_ack_enabled=False,
                no_tools=True,
                no_skills=True,
                no_memory=True,
                no_heartbeat=True,
            )
            app = create_app(
                runtime_options=runtime_options,
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                reset = client.post("/api/web/runtime/reset")
                config = client.get("/api/web/config")

            self.assertEqual(200, reset.status_code)
            self.assertFalse(reset.json()["delegated_ack_enabled"])
            self.assertEqual(DEFAULT_SHELL_SAFETY_MODE, reset.json()["shell_safety_mode"])
            self.assertTrue(reset.json()["file_write_enabled"])
            self.assertTrue(reset.json()["cron_mutation_enabled"])
            self.assertFalse(reset.json()["web_private_network_enabled"])

            self.assertEqual(200, config.status_code)
            self.assertFalse(config.json()["runtime"]["delegated_ack_enabled"])
            self.assertEqual(
                DEFAULT_SHELL_SAFETY_MODE,
                config.json()["runtime"]["shell_safety_mode"],
            )
            self.assertTrue(config.json()["runtime"]["file_write_enabled"])
            self.assertTrue(config.json()["runtime"]["cron_mutation_enabled"])
            self.assertFalse(config.json()["runtime"]["web_private_network_enabled"])

            settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "future_setting": "keep-me",
                },
                settings_payload,
            )

            restarted_app = create_app(
                runtime_options=runtime_options,
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(restarted_app) as client:
                restarted_config = client.get("/api/web/config")

            self.assertEqual(200, restarted_config.status_code)
            self.assertFalse(restarted_config.json()["runtime"]["delegated_ack_enabled"])
            self.assertEqual(
                DEFAULT_SHELL_SAFETY_MODE,
                restarted_config.json()["runtime"]["shell_safety_mode"],
            )
            self.assertTrue(restarted_config.json()["runtime"]["file_write_enabled"])
            self.assertTrue(restarted_config.json()["runtime"]["cron_mutation_enabled"])
            self.assertFalse(
                restarted_config.json()["runtime"]["web_private_network_enabled"]
            )

    def test_web_console_asr_provider_switch_updates_config_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            settings_path = workspace / ".echobot" / "runtime_settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(
                json.dumps(
                    {
                        "delegated_ack_enabled": True,
                        "future_setting": "keep-me",
                    },
                    ensure_ascii=False,
                )
                + "\n",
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
                tts_service_builder=build_test_tts_service,
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                updated = client.patch(
                    "/api/web/asr/provider",
                    json={
                        "provider": "backup-asr",
                    },
                )
                config = client.get("/api/web/config")

            self.assertEqual(200, updated.status_code)
            self.assertEqual("backup-asr", updated.json()["selected_asr_provider"])
            self.assertEqual(200, config.status_code)
            self.assertEqual("backup-asr", config.json()["asr"]["selected_asr_provider"])

            self.assertTrue(settings_path.exists())
            settings_payload = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(
                {
                    "delegated_ack_enabled": True,
                    "selected_asr_provider": "backup-asr",
                    "future_setting": "keep-me",
                },
                settings_payload,
            )

            restarted_app = create_app(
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

            with TestClient(restarted_app) as client:
                restarted_config = client.get("/api/web/config")

            self.assertEqual(200, restarted_config.status_code)
            self.assertEqual("backup-asr", restarted_config.json()["asr"]["selected_asr_provider"])

    def test_web_console_stage_background_upload_and_asset_routes_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_live2d_model(workspace)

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
                uploaded = client.post(
                    "/api/web/stage/backgrounds",
                    files={
                        "image": ("sunset.png", b"fake-image-bytes", "image/png"),
                    },
                )
                config = client.get("/api/web/config")

                self.assertEqual(200, uploaded.status_code)
                uploaded_payload = uploaded.json()
                self.assertTrue(
                    any(item["label"] == "sunset" for item in uploaded_payload["backgrounds"])
                )

                background_item = next(
                    item
                    for item in uploaded_payload["backgrounds"]
                    if item["label"] == "sunset"
                )
                self.assertEqual("uploaded", background_item["kind"])
                asset_response = client.get(background_item["url"])

                self.assertEqual(200, asset_response.status_code)
                self.assertEqual(b"fake-image-bytes", asset_response.content)
                self.assertEqual(200, config.status_code)
                self.assertTrue(
                    any(item["label"] == "sunset" for item in config.json()["stage"]["backgrounds"])
                )

    def test_web_console_live2d_folder_upload_and_asset_routes_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_live2d_model(workspace)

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

            model_payload = {
                "Version": 3,
                "FileReferences": {
                    "Moc": "cat.moc3",
                    "Textures": [
                        "textures/texture_00.png",
                    ],
                    "DisplayInfo": "cat.cdi3.json",
                },
            }
            display_info_payload = {
                "Version": 3,
                "Parameters": [
                    {"Id": "ParamMouthOpenY", "Name": "Mouth Open"},
                    {"Id": "ParamMouthForm", "Name": "Mouth Form"},
                ],
            }

            with TestClient(app) as client:
                uploaded = client.post(
                    "/api/web/live2d",
                    files=[
                        (
                            "files",
                            ("cat.model3.json", json.dumps(model_payload, ensure_ascii=False), "application/json"),
                        ),
                        ("relative_paths", (None, "cat_model/runtime/cat.model3.json")),
                        (
                            "files",
                            ("cat.cdi3.json", json.dumps(display_info_payload, ensure_ascii=False), "application/json"),
                        ),
                        ("relative_paths", (None, "cat_model/runtime/cat.cdi3.json")),
                        ("files", ("cat.moc3", b"fake-cat-moc3", "application/octet-stream")),
                        ("relative_paths", (None, "cat_model/runtime/cat.moc3")),
                        ("files", ("texture_00.png", b"fake-cat-png", "image/png")),
                        ("relative_paths", (None, "cat_model/runtime/textures/texture_00.png")),
                        ("files", ("README.txt", "ignore-me", "text/plain")),
                        ("relative_paths", (None, "cat_model/README.txt")),
                    ],
                )
                config = client.get("/api/web/config")

                self.assertEqual(200, uploaded.status_code)
                uploaded_payload = uploaded.json()
                uploaded_model = next(
                    item
                    for item in uploaded_payload["models"]
                    if item["selection_key"] == "workspace:cat_model/runtime/cat.model3.json"
                )

                self.assertEqual("workspace", uploaded_model["source"])
                self.assertEqual("cat_model", uploaded_model["directory_name"])
                self.assertEqual("cat", uploaded_model["model_name"])
                self.assertEqual(["ParamMouthOpenY"], uploaded_model["lip_sync_parameter_ids"])

                model_response = client.get(uploaded_model["model_url"])
                texture_response = client.get(
                    f"/api/web/live2d/workspace/{quote('cat_model/runtime/textures/texture_00.png')}",
                )

                self.assertEqual(200, model_response.status_code)
                self.assertIn("DisplayInfo", model_response.text)
                self.assertEqual(200, texture_response.status_code)
                self.assertEqual(b"fake-cat-png", texture_response.content)
                self.assertEqual(200, config.status_code)
                self.assertTrue(
                    any(
                        item["selection_key"] == "workspace:cat_model/runtime/cat.model3.json"
                        for item in config.json()["live2d"]["models"]
                    )
                )

    def test_web_uploads_reject_oversized_content_during_bounded_read(self) -> None:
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
                with patch(
                    "echobot.app.routers.web.MAX_STAGE_BACKGROUND_BYTES",
                    4,
                ):
                    background = client.post(
                        "/api/web/stage/backgrounds",
                        files={"image": ("large.png", b"12345", "image/png")},
                    )
                with patch(
                    "echobot.app.routers.web.MAX_LIVE2D_UPLOAD_TOTAL_BYTES",
                    4,
                ):
                    live2d = client.post(
                        "/api/web/live2d",
                        files=[
                            (
                                "files",
                                ("model.model3.json", b"12345", "application/json"),
                            ),
                            (
                                "relative_paths",
                                (None, "model/model.model3.json"),
                            ),
                        ],
                    )

            self.assertEqual(413, background.status_code)
            self.assertEqual(413, live2d.status_code)

    def test_web_console_discovers_live2d_controls_from_vtube_json_and_scan(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_vtube_live2d_model(workspace)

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
                config = client.get("/api/web/config")

            self.assertEqual(200, config.status_code)
            payload = config.json()["live2d"]
            self.assertEqual("workspace", payload["source"])
            self.assertEqual("yumi", payload["directory_name"])
            self.assertTrue(payload["annotations_writable"])
            self.assertEqual(
                ["smile.exp3.json", "sad.exp3.json"],
                [item["file"] for item in payload["expressions"]],
            )
            self.assertEqual(
                "默认笑脸",
                next(item["note"] for item in payload["expressions"] if item["file"] == "smile.exp3.json"),
            )
            self.assertEqual(
                ["wave.motion3.json", "jump.motion3.json"],
                [item["file"] for item in payload["motions"]],
            )
            self.assertEqual(
                ["hk_exp_smile", "hk_motion_wave", "hk_clear"],
                [item["hotkey_id"] for item in payload["hotkeys"]],
            )
            self.assertEqual(
                ["alt", "digit1"],
                payload["hotkeys"][0]["shortcut_tokens"],
            )
            self.assertEqual("Ctrl + F3", payload["hotkeys"][1]["shortcut_label"])
            self.assertTrue(payload["hotkeys"][2]["supported"])

    def test_web_console_patches_model3_json_with_discovered_live2d_controls(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_vtube_live2d_model(workspace)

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
                config = client.get("/api/web/config")
                model_response = client.get(config.json()["live2d"]["model_url"])

            self.assertEqual(200, config.status_code)
            self.assertEqual(200, model_response.status_code)
            patched_model = model_response.json()
            self.assertEqual(
                ["smile.exp3.json", "sad.exp3.json"],
                [item["File"] for item in patched_model["FileReferences"]["Expressions"]],
            )
            self.assertIn("EchoBotIdle", patched_model["FileReferences"]["Motions"])
            self.assertIn("EchoBotAuto", patched_model["FileReferences"]["Motions"])
            self.assertEqual(
                "wave.motion3.json",
                patched_model["FileReferences"]["Motions"]["EchoBotIdle"][0]["File"],
            )
            self.assertEqual(
                "jump.motion3.json",
                patched_model["FileReferences"]["Motions"]["EchoBotAuto"][0]["File"],
            )

    def test_web_console_can_save_live2d_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_vtube_live2d_model(workspace)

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
                config = client.get("/api/web/config")
                selection_key = config.json()["live2d"]["selection_key"]
                expression_saved = client.patch(
                    "/api/web/live2d/annotations",
                    json={
                        "selection_key": selection_key,
                        "kind": "expression",
                        "file": "sad.exp3.json",
                        "note": "悲伤播报",
                    },
                )
                motion_saved = client.patch(
                    "/api/web/live2d/annotations",
                    json={
                        "selection_key": selection_key,
                        "kind": "motion",
                        "file": "jump.motion3.json",
                        "note": "高兴时播放",
                    },
                )
                refreshed = client.get("/api/web/config")

            self.assertEqual(200, expression_saved.status_code)
            self.assertEqual(200, motion_saved.status_code)
            annotations_path = (
                workspace
                / ".echobot"
                / "live2d"
                / "yumi"
                / "echobot.live2d.json"
            )
            annotations_payload = json.loads(annotations_path.read_text(encoding="utf-8"))
            self.assertEqual("悲伤播报", annotations_payload["expressions"]["sad.exp3.json"])
            self.assertEqual("高兴时播放", annotations_payload["motions"]["jump.motion3.json"])
            self.assertEqual(
                "悲伤播报",
                next(
                    item["note"]
                    for item in refreshed.json()["live2d"]["expressions"]
                    if item["file"] == "sad.exp3.json"
                ),
            )
            self.assertEqual(
                "高兴时播放",
                next(
                    item["note"]
                    for item in refreshed.json()["live2d"]["motions"]
                    if item["file"] == "jump.motion3.json"
                ),
            )
