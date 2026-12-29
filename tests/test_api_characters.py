from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER, user_storage_key
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_test_context,
    update_split_model_profile,
)


class CharacterApiTests(unittest.TestCase):
    def test_character_profiles_bind_llm_voice_and_live2d_for_session_runtime(self) -> None:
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
                web_config = client.get("/api/web/config")
                live2d_key = web_config.json()["live2d"]["models"][0]["selection_key"]
                llm_profile = client.patch(
                    "/api/llm-models/b",
                    json={
                        "name": "Split LLM",
                        "provider": "private-litellm",
                        "model": "split-llm-model",
                        "base_url": "http://split-llm.test/v1",
                        "api_key": "split-llm-secret",
                    },
                )
                voice_profile = client.patch(
                    "/api/voice-models/c",
                    json={
                        "name": "Split Voice",
                        "tts": {
                            "provider": "openai-compatible",
                            "model": "split-tts-model",
                            "base_url": "http://split-tts.test/v1",
                            "voice": "split-voice",
                            "api_key": "split-tts-secret",
                        },
                        "stt": {
                            "provider": "openai-transcriptions",
                            "model": "split-stt-model",
                            "base_url": "http://split-stt.test/v1",
                            "language": "ja",
                            "api_key": "split-stt-secret",
                        },
                    },
                )
                live2d_profile = client.patch(
                    "/api/live2d-models/d",
                    json={
                        "name": "Split Live2D",
                        "selection_key": live2d_key,
                    },
                )
                created = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Split Host",
                        "prompt": "# Split Host\n\nUse split runtime.",
                        "llm_model_id": "b",
                        "voice_profile_id": "c",
                        "live2d_model_id": "d",
                    },
                )
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": "split-host"},
                )
                context = client.get("/api/sessions/default/runtime-context")
                runtime = app.state.runtime
                provider_settings = runtime.context.agent.provider.settings

            self.assertEqual(200, llm_profile.status_code)
            self.assertEqual(200, voice_profile.status_code)
            self.assertEqual(200, live2d_profile.status_code)
            self.assertEqual(200, created.status_code)
            self.assertEqual("split-host", created.json()["name"])
            self.assertEqual("b", created.json()["llm_model_id"])
            self.assertEqual("c", created.json()["voice_profile_id"])
            self.assertEqual("d", created.json()["live2d_model_id"])

            self.assertEqual(200, switched.status_code)
            self.assertEqual("split-host", switched.json()["role_name"])

            self.assertEqual(200, context.status_code)
            self.assertEqual("split-host", context.json()["role_name"])
            self.assertEqual("b", context.json()["character"]["llm_model_id"])
            self.assertEqual("c", context.json()["character"]["voice_profile_id"])
            self.assertEqual("d", context.json()["character"]["live2d_model_id"])
            self.assertEqual("split-llm-model", context.json()["llm_model"]["model"])
            self.assertEqual("split-voice", context.json()["voice_profile"]["tts"]["voice"])
            self.assertEqual("split-stt-model", context.json()["voice_profile"]["stt"]["model"])
            self.assertEqual(live2d_key, context.json()["live2d_model"]["selection_key"])
            self.assertTrue(context.json()["live2d_model"]["model_url"].endswith(".model3.json"))
            self.assertEqual("split-llm-model", provider_settings.model)
            self.assertEqual("http://split-llm.test/v1", provider_settings.base_url)
            self.assertEqual("split-llm-secret", provider_settings.api_key)
            context_text = json.dumps(context.json())
            self.assertNotIn("split-llm-secret", context_text)
            self.assertNotIn("split-tts-secret", context_text)
            self.assertNotIn("split-stt-secret", context_text)

    def test_character_profiles_combine_role_prompt_and_model_binding(self) -> None:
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

            role_file = workspace / ".echobot" / "roles" / "stage-host.md"

            with TestClient(app) as client:
                profile = update_split_model_profile(
                    client,
                    "b",
                    label="Stage Host Voice",
                    chat={
                        "provider": "private-litellm",
                        "model": "stage-host-chat",
                        "base_url": "http://stage-host.test/v1",
                        "api_key": "stage-host-key",
                    },
                    tts={
                        "provider": "openai-compatible",
                        "model": "tts-stage",
                        "base_url": "http://tts.test/v1",
                        "voice": "alloy-stage",
                        "api_key": "tts-secret",
                    },
                    asr={
                        "provider": "openai-transcriptions",
                        "model": "whisper-stage",
                        "base_url": "http://asr.test/v1",
                        "language": "zh",
                    },
                    live2d={
                        "selection_key": "builtin:hiyori_pro_en",
                    },
                )
                created = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Stage Host",
                        "prompt": "# Stage Host\n\nSpeak clearly.",
                        "model_profile_id": "b",
                        "emotion_maps": [
                            {
                                "emotion": "joy",
                                "expression": "smile.exp3.json",
                                "motion": "wave.motion3.json",
                            },
                        ],
                    },
                )
                listed = client.get("/api/character-profiles")
                detail = client.get("/api/character-profiles/stage-host")
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": "stage-host"},
                )
                updated = client.patch(
                    "/api/character-profiles/stage-host",
                    json={
                        "prompt": "# Stage Host\n\nSpeak with warm energy.",
                        "model_profile_id": "c",
                        "emotion_maps": [
                            {
                                "emotion": "focused",
                                "expression": "serious.exp3.json",
                                "motion": "nod.motion3.json",
                            },
                        ],
                    },
                )
                mapped_stage_event = client.post(
                    "/api/stage/events",
                    json={
                        "kind": "character_state",
                        "session_name": "default",
                        "emotion": "focused",
                    },
                )
                console_config = client.get("/api/web/config")
                role_bindings = client.get("/api/model-profiles/role-bindings")
                character_settings_after_update = json.loads(
                    (workspace / ".echobot" / "character_profiles.json").read_text(
                        encoding="utf-8",
                    ),
                )
                cleared = client.patch(
                    "/api/character-profiles/stage-host",
                    json={"clear_model_profile_binding": True},
                )
                role_bindings_after_clear = client.get("/api/model-profiles/role-bindings")
                deleted = client.delete("/api/character-profiles/stage-host")
                listed_after_delete = client.get("/api/character-profiles")

            self.assertEqual(200, profile.status_code)
            self.assertEqual(200, created.status_code)
            self.assertEqual("stage-host", created.json()["name"])
            self.assertEqual("b", created.json()["model_profile_id"])
            self.assertEqual("b", created.json()["effective_model_profile_id"])
            self.assertEqual("Stage Host Voice", created.json()["model_profile_label"])
            self.assertEqual("stage-host-chat", created.json()["chat_model"])
            self.assertEqual("alloy-stage", created.json()["tts_voice"])
            self.assertEqual("whisper-stage", created.json()["asr_model"])
            self.assertEqual("builtin:hiyori_pro_en", created.json()["live2d_selection_key"])
            self.assertEqual(
                [
                    {
                        "emotion": "joy",
                        "expression": "smile.exp3.json",
                        "motion": "wave.motion3.json",
                    },
                ],
                created.json()["emotion_maps"],
            )
            self.assertTrue(str(created.json()["source_path"]).endswith("stage-host.md"))

            self.assertEqual(200, listed.status_code)
            listed_names = [item["name"] for item in listed.json()["characters"]]
            self.assertEqual(["default", "stage-host"], listed_names)
            self.assertEqual(5, len(listed.json()["model_profiles"]))

            self.assertEqual(200, detail.status_code)
            self.assertEqual("# Stage Host\n\nSpeak clearly.", detail.json()["prompt"])

            self.assertEqual(200, switched.status_code)
            self.assertEqual("stage-host", switched.json()["role_name"])

            self.assertEqual(200, updated.status_code)
            self.assertEqual("c", updated.json()["model_profile_id"])
            self.assertEqual("# Stage Host\n\nSpeak with warm energy.", updated.json()["prompt"])
            self.assertEqual(
                [
                    {
                        "emotion": "focused",
                        "expression": "serious.exp3.json",
                        "motion": "nod.motion3.json",
                    },
                ],
                updated.json()["emotion_maps"],
            )

            self.assertEqual(200, mapped_stage_event.status_code)
            self.assertEqual("focused", mapped_stage_event.json()["emotion"])
            self.assertEqual("serious.exp3.json", mapped_stage_event.json()["expression"])
            self.assertEqual("nod.motion3.json", mapped_stage_event.json()["motion"])

            self.assertEqual(200, console_config.status_code)
            self.assertEqual("c", console_config.json()["model_profiles"]["active_profile_id"])
            self.assertEqual(200, role_bindings.status_code)
            self.assertEqual("c", role_bindings.json()["stage-host"])
            self.assertEqual(
                "c",
                character_settings_after_update["roles"]["stage-host"]["model_profile_id"],
            )

            self.assertEqual(200, cleared.status_code)
            self.assertEqual("", cleared.json()["model_profile_id"])
            self.assertEqual(200, role_bindings_after_clear.status_code)
            self.assertNotIn("stage-host", role_bindings_after_clear.json())

            self.assertEqual(200, deleted.status_code)
            self.assertTrue(deleted.json()["deleted"])
            self.assertEqual("stage-host", deleted.json()["name"])
            self.assertFalse(role_file.exists())

            self.assertEqual(200, listed_after_delete.status_code)
            self.assertEqual(
                ["default"],
                [item["name"] for item in listed_after_delete.json()["characters"]],
            )

    def test_character_profile_rename_preserves_bindings_and_session_role(self) -> None:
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

            old_role_file = workspace / ".echobot" / "roles" / "old-host.md"
            new_role_file = workspace / ".echobot" / "roles" / "renamed-host.md"

            with TestClient(app) as client:
                update_split_model_profile(
                    client,
                    "b",
                    label="Rename LLM",
                    chat={
                        "provider": "private-litellm",
                        "model": "rename-chat",
                        "base_url": "http://rename.test/v1",
                    },
                )
                created = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Old Host",
                        "prompt": "# Old Host\n\nSpeak clearly.",
                        "model_profile_id": "b",
                        "llm_model_id": "b",
                        "default_channel_type": "telegram",
                        "default_channel_integration_id": "telegram",
                        "emotion_maps": [
                            {
                                "emotion": "joy",
                                "expression": "smile.exp3.json",
                                "motion": "wave.motion3.json",
                            },
                        ],
                    },
                )
                session = client.post(
                    "/api/sessions",
                    json={
                        "name": "Rename Session",
                        "role_name": "Old Host",
                    },
                )
                renamed = client.patch(
                    "/api/character-profiles/old-host",
                    json={
                        "name": "Renamed Host",
                        "prompt": "# Renamed Host\n\nKeep the old bindings.",
                    },
                )
                old_detail = client.get("/api/character-profiles/old-host")
                new_detail = client.get("/api/character-profiles/renamed-host")
                session_detail = client.get("/api/sessions/rename-session")
                runtime_context = client.get("/api/sessions/rename-session/runtime-context")

            self.assertEqual(200, created.status_code)
            self.assertEqual(200, session.status_code)
            self.assertTrue(str(created.json()["source_path"]).endswith("old-host.md"))

            self.assertEqual(200, renamed.status_code)
            self.assertEqual("renamed-host", renamed.json()["name"])
            self.assertEqual("# Renamed Host\n\nKeep the old bindings.", renamed.json()["prompt"])
            self.assertEqual("b", renamed.json()["model_profile_id"])
            self.assertEqual("b", renamed.json()["llm_model_id"])
            self.assertEqual("telegram", renamed.json()["default_channel_type"])
            self.assertEqual("telegram", renamed.json()["default_channel_integration_id"])
            self.assertEqual(
                [
                    {
                        "emotion": "joy",
                        "expression": "smile.exp3.json",
                        "motion": "wave.motion3.json",
                    },
                ],
                renamed.json()["emotion_maps"],
            )
            self.assertEqual(404, old_detail.status_code)
            self.assertEqual(200, new_detail.status_code)
            self.assertEqual("renamed-host", new_detail.json()["name"])
            self.assertFalse(old_role_file.exists())
            self.assertTrue(new_role_file.exists())

            self.assertEqual(200, session_detail.status_code)
            self.assertEqual("renamed-host", session_detail.json()["role_name"])
            self.assertEqual("telegram", session_detail.json()["channel_integration_id"])

            self.assertEqual(200, runtime_context.status_code)
            self.assertEqual("renamed-host", runtime_context.json()["role_name"])
            self.assertEqual("rename-chat", runtime_context.json()["llm_model"]["model"])

    def test_character_profile_package_export_import_and_redacts_secrets(self) -> None:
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
                profile = update_split_model_profile(
                    client,
                    "b",
                    label="Package Voice",
                    chat={
                        "provider": "private-litellm",
                        "model": "package-chat",
                        "base_url": "http://package.test/v1",
                        "api_key": "package-secret-key",
                    },
                    tts={
                        "provider": "openai-compatible",
                        "model": "tts-package",
                        "base_url": "http://tts-package.test/v1",
                        "voice": "alloy-package",
                        "api_key": "tts-package-secret",
                    },
                    live2d={
                        "selection_key": "builtin:hiyori_pro_en",
                    },
                )
                created = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Package Host",
                        "prompt": "# Package Host\n\nSpeak from a package.",
                        "model_profile_id": "b",
                        "default_channel_type": "telegram",
                        "default_channel_integration_id": "telegram",
                        "emotion_maps": [
                            {
                                "emotion": "joy",
                                "expression": "smile.exp3.json",
                                "motion": "wave.motion3.json",
                            },
                        ],
                    },
                )
                exported = client.get("/api/character-profiles/package-host/package")
                package_payload = exported.json()
                package_text = json.dumps(package_payload)
                imported = client.post(
                    "/api/character-profiles/package",
                    json={
                        **package_payload,
                        "import_name": "Imported Host",
                    },
                )
                duplicate = client.post(
                    "/api/character-profiles/package",
                    json={
                        **package_payload,
                        "import_name": "Imported Host",
                    },
                )
                overwritten = client.post(
                    "/api/character-profiles/package",
                    json={
                        **package_payload,
                        "import_name": "Imported Host",
                        "overwrite": True,
                        "character": {
                            **package_payload["character"],
                            "prompt": "# Imported Host\n\nOverwritten.",
                            "emotion_maps": [
                                {
                                    "emotion": "focused",
                                    "expression": "serious.exp3.json",
                                    "motion": "nod.motion3.json",
                                },
                            ],
                        },
                    },
                )
                listed = client.get("/api/character-profiles")
                bad_version = client.post(
                    "/api/character-profiles/package",
                    json={
                        **package_payload,
                        "package_version": 999,
                        "import_name": "Bad Version",
                    },
                )
                malformed = client.post(
                    "/api/character-profiles/package",
                    json={
                        "package_version": 1,
                        "character": "not-object",
                    },
                )
                too_long = client.post(
                    "/api/character-profiles/package",
                    json={
                        **package_payload,
                        "import_name": "Too Long",
                        "character": {
                            **package_payload["character"],
                            "prompt": "x" * 60001,
                        },
                    },
                )

            self.assertEqual(200, profile.status_code)
            self.assertEqual(200, created.status_code)

            self.assertEqual(200, exported.status_code)
            self.assertEqual(1, package_payload["package_version"])
            self.assertEqual("package-host", package_payload["character"]["name"])
            self.assertEqual("# Package Host\n\nSpeak from a package.", package_payload["character"]["prompt"])
            self.assertEqual("b", package_payload["character"]["model_profile_id"])
            self.assertEqual("telegram", package_payload["character"]["default_channel_type"])
            self.assertEqual(
                "telegram",
                package_payload["character"]["default_channel_integration_id"],
            )
            self.assertEqual(
                [
                    {
                        "emotion": "joy",
                        "expression": "smile.exp3.json",
                        "motion": "wave.motion3.json",
                    },
                ],
                package_payload["character"]["emotion_maps"],
            )
            self.assertEqual("b", package_payload["model_profile_snapshot"]["profile_id"])
            self.assertEqual("package-chat", package_payload["model_profile_snapshot"]["chat"]["model"])
            self.assertTrue(package_payload["model_profile_snapshot"]["chat"]["api_key_configured"])
            self.assertNotIn("package-secret-key", package_text)
            self.assertNotIn("tts-package-secret", package_text)
            self.assertNotIn('"api_key":', package_text)

            self.assertEqual(200, imported.status_code)
            self.assertEqual("imported-host", imported.json()["name"])
            self.assertEqual("b", imported.json()["model_profile_id"])
            self.assertEqual("telegram", imported.json()["default_channel_type"])
            self.assertEqual("telegram", imported.json()["default_channel_integration_id"])
            self.assertEqual("joy", imported.json()["emotion_maps"][0]["emotion"])

            self.assertEqual(409, duplicate.status_code)

            self.assertEqual(200, overwritten.status_code)
            self.assertEqual("# Imported Host\n\nOverwritten.", overwritten.json()["prompt"])
            self.assertEqual("focused", overwritten.json()["emotion_maps"][0]["emotion"])

            self.assertEqual(200, listed.status_code)
            self.assertIn("imported-host", [item["name"] for item in listed.json()["characters"]])

            self.assertEqual(400, bad_version.status_code)
            self.assertEqual(400, malformed.status_code)
            self.assertEqual(400, too_long.status_code)

    def test_openwebui_bridge_targets_user_scoped_stage_and_chat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": (
                        "bridge-secret-0123456789abcdef0123456789"
                    ),
                    "ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS": (
                        "alpha@example.test,beta@example.test"
                    ),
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

                auth_headers = {
                    "Authorization": (
                        "Bearer bridge-secret-0123456789abcdef0123456789"
                    ),
                }
                with TestClient(app) as client:
                    missing_target = client.post(
                        "/api/openwebui/chat",
                        headers=auth_headers,
                        json={
                            "session_name": "demo",
                            "prompt": "ping",
                        },
                    )
                    stage_event = client.post(
                        "/api/openwebui/stage/events",
                        headers=auth_headers,
                        json={
                            "target_user_id": "alpha@example.test",
                            "session_name": "demo",
                            "text": "hello from Open WebUI",
                            "emotion": "joy",
                            "expression": "smile.exp3.json",
                            "motion": "wave.motion3.json",
                            "speaker": "Operator",
                        },
                    )
                    oversized_stage_event = client.post(
                        "/api/openwebui/stage/events",
                        headers=auth_headers,
                        json={
                            "target_user_id": "alpha@example.test",
                            "session_name": "demo",
                            "text": "x" * 8193,
                        },
                    )
                    chat = client.post(
                        "/api/openwebui/chat",
                        headers=auth_headers,
                        json={
                            "target_user_id": "alpha@example.test",
                            "session_name": "demo",
                            "prompt": "ping",
                        },
                    )
                    alpha_sessions = client.get(
                        "/api/openwebui/sessions?target_user_id=alpha@example.test",
                        headers=auth_headers,
                    )
                    beta_sessions = client.get(
                        "/api/openwebui/sessions?target_user_id=beta@example.test",
                        headers=auth_headers,
                    )
                    force_agent = client.post(
                        "/api/openwebui/chat",
                        headers=auth_headers,
                        json={
                            "target_user_id": "alpha@example.test",
                            "session_name": "demo",
                            "prompt": "run tools",
                            "route_mode": "force_agent",
                        },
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

            self.assertEqual(400, missing_target.status_code)
            self.assertEqual("target_user_id is required", missing_target.json()["detail"])
            self.assertEqual(200, stage_event.status_code)
            self.assertEqual(422, oversized_stage_event.status_code)
            self.assertEqual("assistant_final", stage_event.json()["kind"])
            self.assertEqual("openwebui", stage_event.json()["source"])
            self.assertEqual("joy", stage_event.json()["emotion"])
            self.assertEqual("smile.exp3.json", stage_event.json()["expression"])
            self.assertEqual("wave.motion3.json", stage_event.json()["motion"])
            self.assertEqual(
                ["hello from Open WebUI", "pong"],
                [item.text for item in alpha_history],
            )
            self.assertEqual("openwebui", alpha_history[1].source)
            self.assertEqual("chat", alpha_history[1].metadata["openwebui_operation"])
            self.assertEqual([], beta_history)
            self.assertEqual(200, chat.status_code)
            self.assertEqual("demo", chat.json()["session_name"])
            self.assertEqual("pong", chat.json()["response"])
            self.assertEqual(200, alpha_sessions.status_code)
            self.assertIn("demo", [item["name"] for item in alpha_sessions.json()])
            self.assertEqual(200, beta_sessions.status_code)
            self.assertNotIn("demo", [item["name"] for item in beta_sessions.json()])
            self.assertEqual(403, force_agent.status_code)
            self.assertEqual(
                "Open WebUI operator-agent mode is disabled",
                force_agent.json()["detail"],
            )

    def test_openwebui_bridge_default_user_and_allowed_targets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": (
                        "bridge-secret-0123456789abcdef0123456789"
                    ),
                    "ECHOBOT_OPENWEBUI_BRIDGE_USER_ID": "alpha@example.test",
                    "ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS": "alpha@example.test",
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

                auth_headers = {
                    "Authorization": (
                        "Bearer bridge-secret-0123456789abcdef0123456789"
                    ),
                }
                with TestClient(app) as client:
                    default_user_chat = client.post(
                        "/api/openwebui/chat",
                        headers=auth_headers,
                        json={
                            "session_name": "demo",
                            "prompt": "ping",
                        },
                    )
                    disallowed_stage = client.post(
                        "/api/openwebui/stage/events",
                        headers=auth_headers,
                        json={
                            "target_user_id": "beta@example.test",
                            "session_name": "demo",
                            "text": "blocked",
                        },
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

            self.assertEqual(200, default_user_chat.status_code)
            self.assertEqual("demo", default_user_chat.json()["session_name"])
            self.assertEqual(403, disallowed_stage.status_code)
            self.assertEqual("target_user_id is not allowed", disallowed_stage.json()["detail"])
            self.assertEqual(["pong"], [item.text for item in alpha_history])
            self.assertEqual([], beta_history)

    def test_openwebui_bridge_denies_cross_user_target_when_allowlist_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": (
                        "bridge-secret-0123456789abcdef0123456789"
                    ),
                    "ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS": "",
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
                    rejected = client.post(
                        "/api/openwebui/chat",
                        headers={
                            "Authorization": (
                                "Bearer bridge-secret-0123456789abcdef0123456789"
                            ),
                            DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test",
                        },
                        json={
                            "target_user_id": "beta@example.test",
                            "session_name": "demo",
                            "prompt": "cross-user request",
                        },
                    )
                    runtime = app.state.runtime
                    beta_history = runtime.stage_event_broker.history(
                        user_storage_key("beta@example.test"),
                        "demo",
                    )

            self.assertEqual(403, rejected.status_code)
            self.assertEqual("target_user_id is not allowed", rejected.json()["detail"])
            self.assertEqual([], beta_history)
