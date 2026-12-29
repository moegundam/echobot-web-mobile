from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_test_asr_service,
    build_test_context,
    build_test_tts_service,
    write_test_hiyori_live2d_model,
    write_test_live2d_model,
    write_test_split_runtime_live2d_models,
    write_test_vtube_live2d_model,
)


class MediaApiTests(unittest.TestCase):
    def test_web_console_can_save_live2d_hotkeys(self) -> None:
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
                hotkey_saved = client.patch(
                    "/api/web/live2d/hotkeys",
                    json={
                        "selection_key": selection_key,
                        "hotkey_key": "hk_motion_wave",
                        "shortcut_tokens": ["Shift", "N2"],
                    },
                )
                hotkey_cleared = client.patch(
                    "/api/web/live2d/hotkeys",
                    json={
                        "selection_key": selection_key,
                        "hotkey_key": "hk_clear",
                        "shortcut_tokens": [],
                    },
                )
                refreshed = client.get("/api/web/config")

            self.assertEqual(200, hotkey_saved.status_code)
            self.assertEqual(
                ["shift", "digit2"],
                hotkey_saved.json()["shortcut_tokens"],
            )
            self.assertEqual("Shift + 2", hotkey_saved.json()["shortcut_label"])
            self.assertEqual(200, hotkey_cleared.status_code)
            self.assertEqual([], hotkey_cleared.json()["shortcut_tokens"])
            self.assertEqual("Unassigned", hotkey_cleared.json()["shortcut_label"])

            annotations_path = (
                workspace
                / ".echobot"
                / "live2d"
                / "yumi"
                / "echobot.live2d.json"
            )
            annotations_payload = json.loads(annotations_path.read_text(encoding="utf-8"))
            self.assertEqual(
                ["shift", "digit2"],
                annotations_payload["hotkeys"]["hk_motion_wave"]["shortcut_tokens"],
            )
            self.assertEqual(
                [],
                annotations_payload["hotkeys"]["hk_clear"]["shortcut_tokens"],
            )
            refreshed_hotkeys = {
                item["hotkey_key"]: item
                for item in refreshed.json()["live2d"]["hotkeys"]
            }
            self.assertEqual(
                ["shift", "digit2"],
                refreshed_hotkeys["hk_motion_wave"]["shortcut_tokens"],
            )
            self.assertEqual(
                "Shift + 2",
                refreshed_hotkeys["hk_motion_wave"]["shortcut_label"],
            )
            self.assertEqual(
                [],
                refreshed_hotkeys["hk_clear"]["shortcut_tokens"],
            )

    def test_web_console_can_restore_live2d_hotkey_defaults(self) -> None:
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
                saved = client.patch(
                    "/api/web/live2d/hotkeys",
                    json={
                        "selection_key": selection_key,
                        "hotkey_key": "hk_motion_wave",
                        "shortcut_tokens": ["Shift", "N2"],
                    },
                )
                restored = client.patch(
                    "/api/web/live2d/hotkeys",
                    json={
                        "selection_key": selection_key,
                        "hotkey_key": "hk_motion_wave",
                        "restore_default": True,
                    },
                )
                refreshed = client.get("/api/web/config")

            self.assertEqual(200, saved.status_code)
            self.assertEqual(200, restored.status_code)
            self.assertEqual(
                ["control", "f3"],
                restored.json()["shortcut_tokens"],
            )
            self.assertEqual("Ctrl + F3", restored.json()["shortcut_label"])

            annotations_path = (
                workspace
                / ".echobot"
                / "live2d"
                / "yumi"
                / "echobot.live2d.json"
            )
            annotations_payload = json.loads(annotations_path.read_text(encoding="utf-8"))
            self.assertNotIn("hk_motion_wave", annotations_payload["hotkeys"])

            refreshed_hotkeys = {
                item["hotkey_key"]: item
                for item in refreshed.json()["live2d"]["hotkeys"]
            }
            self.assertEqual(
                ["control", "f3"],
                refreshed_hotkeys["hk_motion_wave"]["shortcut_tokens"],
            )
            self.assertEqual(
                "Ctrl + F3",
                refreshed_hotkeys["hk_motion_wave"]["shortcut_label"],
            )

    def test_web_console_isolates_live2d_annotations_per_runtime_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_split_runtime_live2d_models(workspace)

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
                workspace_models = [
                    item
                    for item in config.json()["live2d"]["models"]
                    if item["source"] == "workspace"
                ]
                alpha_model = next(
                    item
                    for item in workspace_models
                    if item["model_name"] == "alpha"
                )
                beta_model = next(
                    item
                    for item in workspace_models
                    if item["model_name"] == "beta"
                )

                alpha_saved = client.patch(
                    "/api/web/live2d/annotations",
                    json={
                        "selection_key": alpha_model["selection_key"],
                        "kind": "expression",
                        "file": "smile.exp3.json",
                        "note": "alpha custom note",
                    },
                )
                beta_hotkey_saved = client.patch(
                    "/api/web/live2d/hotkeys",
                    json={
                        "selection_key": beta_model["selection_key"],
                        "hotkey_key": "hk_smile",
                        "shortcut_tokens": ["Alt", "Digit9"],
                    },
                )
                refreshed = client.get("/api/web/config")

            self.assertEqual(200, alpha_saved.status_code)
            self.assertEqual(200, beta_hotkey_saved.status_code)

            alpha_annotations_path = (
                workspace
                / ".echobot"
                / "live2d"
                / "duo"
                / "alpha"
                / "echobot.live2d.json"
            )
            beta_annotations_path = (
                workspace
                / ".echobot"
                / "live2d"
                / "duo"
                / "beta"
                / "echobot.live2d.json"
            )
            alpha_annotations = json.loads(alpha_annotations_path.read_text(encoding="utf-8"))
            beta_annotations = json.loads(beta_annotations_path.read_text(encoding="utf-8"))

            self.assertEqual(
                "alpha custom note",
                alpha_annotations["expressions"]["smile.exp3.json"],
            )
            self.assertEqual(
                "beta default note",
                beta_annotations["expressions"]["smile.exp3.json"],
            )
            self.assertNotIn("hk_smile", alpha_annotations["hotkeys"])
            self.assertEqual(
                ["alt", "digit9"],
                beta_annotations["hotkeys"]["hk_smile"]["shortcut_tokens"],
            )

            refreshed_models = {
                item["model_name"]: item
                for item in refreshed.json()["live2d"]["models"]
                if item["source"] == "workspace"
            }
            self.assertEqual(
                "alpha custom note",
                next(
                    item["note"]
                    for item in refreshed_models["alpha"]["expressions"]
                    if item["file"] == "smile.exp3.json"
                ),
            )
            self.assertEqual(
                "beta default note",
                next(
                    item["note"]
                    for item in refreshed_models["beta"]["expressions"]
                    if item["file"] == "smile.exp3.json"
                ),
            )
            self.assertEqual(
                ["alt", "digit9"],
                next(
                    item["shortcut_tokens"]
                    for item in refreshed_models["beta"]["hotkeys"]
                    if item["hotkey_key"] == "hk_smile"
                ),
            )

    def test_web_console_prefers_configured_live2d_model_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_live2d_model(workspace)
            write_test_hiyori_live2d_model(workspace)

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

            with patch.dict(
                os.environ,
                {"ECHOBOT_WEB_LIVE2D_MODEL": "hiyori_pro_en"},
                clear=False,
            ):
                with TestClient(app) as client:
                    config = client.get("/api/web/config")

            self.assertEqual(200, config.status_code)
            payload = config.json()
            self.assertEqual("hiyori_pro_t11", payload["live2d"]["model_name"])
            self.assertEqual("hiyori_pro_en", payload["live2d"]["directory_name"])
            self.assertEqual(
                "workspace:hiyori_pro_en/runtime/hiyori_pro_t11.model3.json",
                payload["live2d"]["selection_key"],
            )
            self.assertIn(
                "/api/web/live2d/workspace/hiyori_pro_en/runtime/hiyori_pro_t11.model3.json",
                payload["live2d"]["model_url"],
            )

    def test_web_console_falls_back_when_configured_live2d_model_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_live2d_model(workspace)
            write_test_hiyori_live2d_model(workspace)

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

            with patch.dict(
                os.environ,
                {"ECHOBOT_WEB_LIVE2D_MODEL": "missing-model"},
                clear=False,
            ):
                with TestClient(app) as client:
                    config = client.get("/api/web/config")

            self.assertEqual(200, config.status_code)
            payload = config.json()
            self.assertIn("%E5%85%94%E5%85%94", payload["live2d"]["model_url"])

    def test_web_console_uses_builtin_live2d_when_workspace_has_none(self) -> None:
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
                config = client.get("/api/web/config")

            self.assertEqual(200, config.status_code)
            payload = config.json()
            self.assertTrue(payload["live2d"]["available"])
            self.assertIn("/api/web/live2d/builtin/", payload["live2d"]["model_url"])

    def test_web_console_can_select_builtin_live2d_by_source_prefixed_name(self) -> None:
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

            with patch.dict(
                os.environ,
                {"ECHOBOT_WEB_LIVE2D_MODEL": "builtin:mao_pro_en"},
                clear=False,
            ):
                with TestClient(app) as client:
                    config = client.get("/api/web/config")
                    payload = config.json()
                    model_response = client.get(payload["live2d"]["model_url"])

            self.assertEqual(200, config.status_code)
            self.assertEqual("mao_pro_en", payload["live2d"]["directory_name"])
            self.assertEqual(
                "builtin:mao_pro_en/runtime/mao_pro.model3.json",
                payload["live2d"]["selection_key"],
            )
            self.assertEqual(["ParamA"], payload["live2d"]["lip_sync_parameter_ids"])
            self.assertIn("/api/web/live2d/builtin/mao_pro_en/", payload["live2d"]["model_url"])
            self.assertEqual(200, model_response.status_code)

    def test_web_tts_routes_work_with_injected_service(self) -> None:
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
                voices = client.get("/api/web/tts/voices?provider=edge")
                kokoro_voices = client.get("/api/web/tts/voices?provider=kokoro")
                speech = client.post(
                    "/api/web/tts",
                    json={
                        "text": "你好",
                        "provider": "edge",
                        "voice": "zh-CN-XiaoxiaoNeural",
                    },
                )
                kokoro_speech = client.post(
                    "/api/web/tts",
                    json={
                        "text": "你好",
                        "provider": "kokoro",
                        "voice": "zf_001",
                    },
                )

            self.assertEqual(200, voices.status_code)
            self.assertEqual("edge", voices.json()["provider"])
            self.assertEqual("zh-CN-XiaoxiaoNeural", voices.json()["voices"][0]["short_name"])
            self.assertEqual(200, kokoro_voices.status_code)
            self.assertEqual("kokoro", kokoro_voices.json()["provider"])
            self.assertEqual("zf_001", kokoro_voices.json()["voices"][0]["short_name"])

            self.assertEqual(200, speech.status_code)
            self.assertEqual("audio/mpeg", speech.headers["content-type"])
            self.assertEqual("edge", speech.headers["x-tts-provider"])
            self.assertEqual("zh-CN-XiaoxiaoNeural", speech.headers["x-tts-voice"])
            self.assertIn(b"fake-audio:zh-CN-XiaoxiaoNeural:\xe4\xbd\xa0\xe5\xa5\xbd", speech.content)
            self.assertEqual(200, kokoro_speech.status_code)
            self.assertEqual("audio/wav", kokoro_speech.headers["content-type"])
            self.assertEqual("kokoro", kokoro_speech.headers["x-tts-provider"])
            self.assertEqual("zf_001", kokoro_speech.headers["x-tts-voice"])
            self.assertIn(b"fake-kokoro:zf_001:\xe4\xbd\xa0\xe5\xa5\xbd", kokoro_speech.content)

    def test_web_tts_endpoint_ignores_emojis(self) -> None:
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
                speech = client.post(
                    "/api/web/tts",
                    json={
                        "text": "Hello 😊 world",
                        "provider": "edge",
                        "voice": "zh-CN-XiaoxiaoNeural",
                    },
                )
                emoji_only_speech = client.post(
                    "/api/web/tts",
                    json={
                        "text": "😊🎉",
                        "provider": "edge",
                        "voice": "zh-CN-XiaoxiaoNeural",
                    },
                )

            self.assertEqual(200, speech.status_code)
            self.assertEqual(
                b"fake-audio:zh-CN-XiaoxiaoNeural:Hello world",
                speech.content,
            )
            self.assertEqual(400, emoji_only_speech.status_code)
            self.assertEqual(
                "TTS text must not be empty",
                emoji_only_speech.json()["detail"],
            )

    def test_web_asr_routes_work_with_injected_service(self) -> None:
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
                status = client.get("/api/web/asr/status")
                transcript = client.post(
                    "/api/web/asr",
                    content=b"fake-wav",
                    headers={"content-type": "audio/wav"},
                )
                with client.websocket_connect("/api/web/asr/ws") as websocket:
                    ready_event = websocket.receive_json()
                    websocket.send_bytes(b"hello from websocket")
                    transcript_event = websocket.receive_json()
                    websocket.send_text("flush")
                    flush_event = websocket.receive_json()

            self.assertEqual(200, status.status_code)
            self.assertTrue(status.json()["available"])
            self.assertEqual("ready", status.json()["state"])

            self.assertEqual(200, transcript.status_code)
            self.assertEqual("zh", transcript.json()["language"])
            self.assertEqual("voice-8", transcript.json()["text"])

            self.assertEqual("ready", ready_event["type"])
            self.assertEqual(16000, ready_event["sample_rate"])
            self.assertEqual("transcript", transcript_event["type"])
            self.assertEqual("hello from websocket", transcript_event["text"])
            self.assertEqual("flush_complete", flush_event["type"])

    def test_web_asr_rejects_oversized_http_and_websocket_audio(self) -> None:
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
                with patch("echobot.app.routers.web.MAX_ASR_REQUEST_BYTES", 4):
                    http_response = client.post(
                        "/api/web/asr",
                        content=b"12345",
                        headers={"content-type": "audio/wav"},
                    )
                with patch("echobot.app.routers.web.MAX_ASR_WEBSOCKET_FRAME_BYTES", 4):
                    with client.websocket_connect("/api/web/asr/ws") as websocket:
                        websocket.receive_json()
                        websocket.send_bytes(b"12345")
                        with self.assertRaises(WebSocketDisconnect) as closed:
                            websocket.receive_json()

            self.assertEqual(413, http_response.status_code)
            self.assertEqual(1009, closed.exception.code)

    def test_authenticated_users_can_open_role_aware_operation_guide(self) -> None:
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
            with TestClient(app) as client:
                missing = client.get("/guide")
                user_guide = client.get("/guide", headers=user_headers)
                operator_guide = client.get("/guide", headers=operator_headers)
                admin_guide = client.get("/guide", headers=admin_headers)
                operator_admin_guide = client.get(
                    "/admin/guide",
                    headers=operator_headers,
                )

            self.assertEqual(401, missing.status_code)
            self.assertEqual(200, user_guide.status_code)
            self.assertEqual(200, operator_guide.status_code)
            self.assertEqual(200, admin_guide.status_code)
            self.assertEqual(403, operator_admin_guide.status_code)

    def test_access_context_exposes_capabilities_without_sensitive_data(self) -> None:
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

            headers_by_role = {
                "user": {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"},
                "operator": {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"},
                "admin": {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"},
            }
            expected = {
                "user": {
                    "role": "user",
                    "can_access_console": False,
                    "can_manage_admin": False,
                    "can_use_agent": False,
                },
                "operator": {
                    "role": "operator",
                    "can_access_console": True,
                    "can_manage_admin": False,
                    "can_use_agent": True,
                },
                "admin": {
                    "role": "admin",
                    "can_access_console": True,
                    "can_manage_admin": True,
                    "can_use_agent": True,
                },
            }
            with TestClient(app) as client:
                missing = client.get("/api/access")
                responses = {
                    role: client.get("/api/access", headers=headers)
                    for role, headers in headers_by_role.items()
                }

            self.assertEqual(401, missing.status_code)
            for role, response in responses.items():
                self.assertEqual(200, response.status_code)
                self.assertEqual(expected[role], response.json())
                serialized = response.text.lower()
                self.assertNotIn("allowlist", serialized)
                self.assertNotIn("api_key", serialized)
                self.assertNotIn("token", serialized)
