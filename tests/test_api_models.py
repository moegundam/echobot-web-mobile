from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot import LLMMessage, LLMResponse
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER, user_storage_key
from echobot.app.services.model_profiles import ModelProfileService
from echobot.app.services.runtime_model_repositories import (
    LLMModelRepository,
    Live2DModelRepository,
    VoiceModelRepository,
)
from echobot.channels.platforms.telegram import TelegramChannel
from echobot.providers.openai_compatible import OpenAICompatibleProvider
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    _start_ready_test_telegram,
    activate_split_model_profile,
    build_test_asr_service,
    build_test_context,
    build_test_tts_service,
    create_split_model_profile,
    delete_split_model_profile,
    set_character_model_binding,
    update_split_model_profile,
)


class ModelApiTests(unittest.TestCase):
    def test_model_profiles_are_user_scoped_and_apply_to_console_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
                    "LLM_API_KEY": "test-key",
                    "LLM_MODEL": "base-chat-model",
                    "LLM_BASE_URL": "http://base-llm.test/v1",
                    "ECHOBOT_TTS_PROVIDER": "edge",
                    "ECHOBOT_ASR_PROVIDER": "sherpa-sense-voice",
                    "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
                    "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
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
                )

                alpha_headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
                beta_headers = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}
                alpha_storage = (
                    workspace
                    / ".echobot"
                    / "users"
                    / user_storage_key("alpha@example.test")
                )

                with TestClient(app) as client:
                    initial = client.get("/api/model-profiles", headers=alpha_headers)
                    base_config = client.get("/api/web/config", headers=alpha_headers)
                    live2d_key = base_config.json()["live2d"]["models"][0]["selection_key"]
                    updated = update_split_model_profile(
                        client,
                        "b",
                        headers=alpha_headers,
                        label="Streamer B",
                        chat={
                            "provider": "private-litellm",
                            "model": "profile-chat-model",
                            "base_url": "http://provider.test/v1",
                            "temperature": 0.4,
                            "max_tokens": 2048,
                            "api_key": "profile-chat-key",
                        },
                        tts={
                            "provider": "openai-compatible",
                            "model": "tts-profile-model",
                            "base_url": "http://tts.test/v1",
                            "voice": "voice-profile",
                            "api_key": "profile-tts-key",
                        },
                        asr={
                            "provider": "openai-transcriptions",
                            "model": "asr-profile-model",
                            "base_url": "http://asr.test/v1",
                            "language": "zh",
                            "api_key": "profile-asr-key",
                        },
                        live2d={
                            "selection_key": live2d_key,
                        },
                    )
                    created = create_split_model_profile(
                        client,
                        headers=alpha_headers,
                        name="Streamer Custom",
                        source_profile_id="b",
                    )
                    duplicate = create_split_model_profile(
                        client,
                        headers=alpha_headers,
                        name="Streamer Custom",
                    )
                    duplicate_secret_update = update_split_model_profile(
                        client,
                        duplicate.json()["profile_id"],
                        headers=alpha_headers,
                        chat={
                            "provider": "openai-compatible",
                            "model": "duplicate-chat-model",
                            "base_url": "http://duplicate-provider.test/v1",
                            "api_key": "duplicate-chat-key",
                        },
                    )
                    activated = activate_split_model_profile(
                        client,
                        created.json()["profile_id"],
                        headers=alpha_headers,
                    )
                    delete_active = delete_split_model_profile(
                        client,
                        created.json()["profile_id"],
                        headers=alpha_headers,
                    )
                    deleted_duplicate = delete_split_model_profile(
                        client,
                        duplicate.json()["profile_id"],
                        headers=alpha_headers,
                    )
                    console_config = client.get("/api/web/config", headers=alpha_headers)
                    beta_profiles = client.get("/api/model-profiles", headers=beta_headers)
                    runtime = app.state.runtime
                    alpha_runtime = next(
                        item
                        for item in runtime.user_runtime_factory.cached_runtimes()
                        if item.user_id == "alpha@example.test"
                    )
                    alpha_provider_model = (
                        alpha_runtime.context.agent.provider.settings.model
                    )
                    alpha_provider_base_url = (
                        alpha_runtime.context.agent.provider.settings.base_url
                    )
                    alpha_provider_api_key = (
                        alpha_runtime.context.agent.provider.settings.api_key
                    )
                    parent_applier_ready = runtime.runtime_profile_applier is not None
                    user_applier_ready = alpha_runtime.runtime_profile_applier is not None

            self.assertEqual(200, initial.status_code)
            self.assertEqual("a", initial.json()["active_profile_id"])
            self.assertEqual(
                ["a", "b", "c", "d", "e"],
                [item["profile_id"] for item in initial.json()["profiles"]],
            )

            self.assertEqual(200, updated.status_code)
            self.assertEqual("Streamer B", updated.json()["label"])
            self.assertEqual("profile-chat-model", updated.json()["chat"]["model"])
            self.assertNotIn("api_key", updated.json()["chat"])
            self.assertTrue(updated.json()["chat"]["api_key_configured"])
            self.assertEqual("profile", updated.json()["chat"]["api_key_source"])
            self.assertTrue(updated.json()["tts"]["api_key_configured"])
            self.assertTrue(updated.json()["asr"]["api_key_configured"])

            self.assertEqual(200, created.status_code)
            self.assertEqual("streamer-custom", created.json()["profile_id"])
            self.assertEqual("Streamer Custom", created.json()["label"])
            self.assertEqual("profile-chat-model", created.json()["chat"]["model"])
            self.assertEqual("http://provider.test/v1", created.json()["chat"]["base_url"])
            self.assertNotIn("api_key", created.json()["chat"])
            self.assertEqual("environment", created.json()["chat"]["api_key_source"])
            self.assertFalse(created.json()["tts"]["api_key_configured"])
            self.assertFalse(created.json()["asr"]["api_key_configured"])

            self.assertEqual(200, duplicate.status_code)
            self.assertEqual("streamer-custom-2", duplicate.json()["profile_id"])
            self.assertEqual(200, duplicate_secret_update.status_code)
            self.assertTrue(
                duplicate_secret_update.json()["chat"]["api_key_configured"],
            )

            self.assertEqual(200, activated.status_code)
            self.assertEqual("streamer-custom", activated.json()["active_profile_id"])
            self.assertEqual(400, delete_active.status_code)
            self.assertIn("Active model profile", delete_active.json()["detail"])
            self.assertEqual(200, deleted_duplicate.status_code)
            self.assertEqual("streamer-custom", deleted_duplicate.json()["active_profile_id"])
            self.assertNotIn(
                "streamer-custom-2",
                [item["profile_id"] for item in deleted_duplicate.json()["profiles"]],
            )

            self.assertEqual(200, console_config.status_code)
            console_profiles = console_config.json()["model_profiles"]
            self.assertEqual("streamer-custom", console_profiles["active_profile_id"])
            active_profile = next(
                item
                for item in console_profiles["profiles"]
                if item["profile_id"] == "streamer-custom"
            )
            self.assertEqual("profile-chat-model", active_profile["chat"]["model"])
            self.assertEqual(live2d_key, active_profile["live2d"]["selection_key"])
            self.assertEqual("openai-compatible", console_config.json()["tts"]["default_provider"])
            self.assertEqual(
                "openai-transcriptions",
                console_config.json()["asr"]["selected_asr_provider"],
            )

            llm_store_text = (alpha_storage / "llm_models.json").read_text(
                encoding="utf-8",
            )
            voice_store_text = (alpha_storage / "voice_profiles.json").read_text(
                encoding="utf-8",
            )
            live2d_store_text = (alpha_storage / "live2d_models.json").read_text(
                encoding="utf-8",
            )
            self.assertIn("profile-chat-model", llm_store_text)
            for canonical_store_text in (
                llm_store_text,
                voice_store_text,
                live2d_store_text,
            ):
                self.assertIn("streamer-custom", canonical_store_text)
                self.assertNotIn("streamer-custom-2", canonical_store_text)
                self.assertNotIn("profile-chat-key", canonical_store_text)
                self.assertNotIn("profile-tts-key", canonical_store_text)
                self.assertNotIn("profile-asr-key", canonical_store_text)
                self.assertNotIn("duplicate-chat-key", canonical_store_text)
                self.assertNotIn("api_key", canonical_store_text)
            llm_secret_text = (alpha_storage / "llm_model_secrets.json").read_text(
                encoding="utf-8",
            )
            voice_secret_text = (alpha_storage / "voice_profile_secrets.json").read_text(
                encoding="utf-8",
            )
            self.assertIn("profile-chat-key", llm_secret_text)
            self.assertIn("profile-tts-key", voice_secret_text)
            self.assertIn("profile-asr-key", voice_secret_text)
            self.assertNotIn("duplicate-chat-key", llm_secret_text)

            self.assertEqual("profile-chat-model", alpha_provider_model)
            self.assertEqual("http://provider.test/v1", alpha_provider_base_url)
            self.assertEqual("test-key", alpha_provider_api_key)
            self.assertTrue(parent_applier_ready)
            self.assertTrue(user_applier_ready)

            self.assertEqual(403, beta_profiles.status_code)

    def test_concurrent_sessions_use_their_character_bound_llm_models(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "LLM_API_KEY": "base-key",
                    "LLM_MODEL": "base-model",
                    "LLM_BASE_URL": "http://base-model.test/v1",
                    "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
                    "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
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
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

                with TestClient(app) as client:
                    for profile_id, model_name in (
                        ("a", "session-model-a"),
                        ("b", "session-model-b"),
                    ):
                        updated = client.patch(
                            f"/api/llm-models/{profile_id}",
                            json={
                                "name": f"Session {profile_id.upper()}",
                                "provider": "test",
                                "model": model_name,
                                "base_url": f"http://{model_name}.test/v1",
                                "api_key": f"{model_name}-key",
                            },
                        )
                        self.assertEqual(200, updated.status_code, updated.text)

                    for role_name, profile_id in (
                        ("session-role-a", "a"),
                        ("session-role-b", "b"),
                    ):
                        character = client.post(
                            "/api/character-profiles",
                            json={
                                "name": role_name,
                                "prompt": f"# {role_name}",
                                "llm_model_id": profile_id,
                            },
                        )
                        self.assertEqual(200, character.status_code, character.text)
                        session = client.post(
                            "/api/sessions",
                            json={
                                "name": role_name,
                                "role_name": role_name,
                                "route_mode": "chat_only",
                            },
                        )
                        self.assertEqual(200, session.status_code, session.text)

                    started_count = 0
                    both_started = asyncio.Event()

                    async def model_echo_stream(provider, _messages, **_kwargs):
                        nonlocal started_count
                        selected_model = provider.settings.model
                        started_count += 1
                        if started_count == 2:
                            both_started.set()
                        await asyncio.wait_for(both_started.wait(), timeout=1)
                        yield selected_model

                    async def run_concurrent_turns():
                        return await asyncio.gather(
                            app.state.runtime.chat_service.run_prompt_stream(
                                "session-role-a",
                                "hello a",
                                route_mode="chat_only",
                            ),
                            app.state.runtime.chat_service.run_prompt_stream(
                                "session-role-b",
                                "hello b",
                                route_mode="chat_only",
                            ),
                        )

                    with patch.object(
                        OpenAICompatibleProvider,
                        "stream_generate",
                        new=model_echo_stream,
                    ):
                        self.assertIsNotNone(client.portal)
                        result_a, result_b = client.portal.call(run_concurrent_turns)

            self.assertEqual("session-model-a", result_a.response_text)
            self.assertEqual("session-model-b", result_b.response_text)

    def test_new_user_model_profiles_seed_from_parent_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "LLM_API_KEY": "base-key",
                    "LLM_MODEL": "base-chat-model",
                    "LLM_BASE_URL": "http://base-llm.test/v1",
                    "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
                    "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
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
                    runtime = app.state.runtime
                    runtime.model_profile_service.update_profile(
                        "b",
                        {
                            "label": "Parent Remote",
                            "chat": {
                                "model": "parent-remote-model",
                                "base_url": "http://parent-remote.test/v1",
                                "api_key": "parent-remote-key",
                            },
                        },
                    )
                    runtime.model_profile_service.activate_profile("b")

                    headers = {DEFAULT_TRUSTED_USER_HEADER: "fresh@example.test"}
                    profiles = client.get("/api/model-profiles", headers=headers)
                    config = client.get("/api/web/config", headers=headers)
                    runtime = app.state.runtime
                    user_runtime = next(
                        item
                        for item in runtime.user_runtime_factory.cached_runtimes()
                        if item.user_id == "fresh@example.test"
                    )

            self.assertEqual(403, profiles.status_code)
            self.assertEqual(200, config.status_code)
            self.assertEqual("b", config.json()["model_profiles"]["active_profile_id"])
            seeded_profile = next(
                item
                for item in config.json()["model_profiles"]["profiles"]
                if item["profile_id"] == "b"
            )
            self.assertEqual("Parent Remote", seeded_profile["label"])
            self.assertEqual("parent-remote-model", seeded_profile["chat"]["model"])
            self.assertEqual("", seeded_profile["chat"]["base_url"])
            self.assertFalse(seeded_profile["chat"]["api_key_configured"])
            self.assertEqual("", seeded_profile["chat"]["api_key_source"])
            provider_settings = user_runtime.context.agent.provider.settings
            self.assertEqual("parent-remote-model", provider_settings.model)
            self.assertEqual("http://parent-remote.test/v1", provider_settings.base_url)
            self.assertEqual("parent-remote-key", provider_settings.api_key)

    def test_legacy_model_profile_write_endpoints_are_retired(self) -> None:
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
                responses = [
                    client.post("/api/model-profiles", json={"label": "Legacy"}),
                    client.patch(
                        "/api/model-profiles/b",
                        json={"chat": {"model": "legacy-write"}},
                    ),
                    client.post("/api/model-profiles/b/activate"),
                    client.delete("/api/model-profiles/b"),
                    client.put(
                        "/api/model-profiles/role-bindings/default",
                        json={"profile_id": "b"},
                    ),
                    client.delete("/api/model-profiles/role-bindings/default"),
                ]

            for response in responses:
                self.assertEqual(410, response.status_code)
                self.assertEqual("true", response.headers.get("Deprecation"))
                self.assertEqual(
                    "model-profiles",
                    response.headers.get("X-EchoBot-Compatibility-Path"),
                )
                self.assertEqual(
                    "domain-runtime-profiles",
                    response.headers.get("X-EchoBot-Replacement-Path"),
                )

    def test_model_profile_role_bindings_apply_on_role_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
                    "LLM_API_KEY": "base-key",
                    "LLM_MODEL": "base-chat-model",
                    "LLM_BASE_URL": "http://base-llm.test/v1",
                    "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
                    "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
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
                alpha_storage = (
                    workspace
                    / ".echobot"
                    / "users"
                    / user_storage_key("alpha@example.test")
                )

                with TestClient(app) as client:
                    updated_profile = update_split_model_profile(
                        client,
                        "b",
                        headers=alpha_headers,
                        label="Helper Voice",
                        chat={
                            "provider": "private-litellm",
                            "model": "role-bound-chat-model",
                            "base_url": "http://role-bound.test/v1",
                            "api_key": "role-bound-key",
                        },
                    )
                    unknown_role = set_character_model_binding(
                        client,
                        "missing-role",
                        "b",
                        headers=alpha_headers,
                    )
                    created_role = client.post(
                        "/api/roles",
                        headers=alpha_headers,
                        json={
                            "name": "Helper Cat",
                            "prompt": "# Helper Cat\n\nStay concise.",
                        },
                    )
                    unknown_profile = set_character_model_binding(
                        client,
                        "helper-cat",
                        "missing-profile",
                        headers=alpha_headers,
                    )
                    bound = set_character_model_binding(
                        client,
                        "helper-cat",
                        "b",
                        headers=alpha_headers,
                    )
                    binding_list = client.get(
                        "/api/model-profiles/role-bindings",
                        headers=alpha_headers,
                    )
                    beta_profiles = client.get(
                        "/api/model-profiles",
                        headers=beta_headers,
                    )
                    switched = client.put(
                        "/api/sessions/default/role",
                        headers=alpha_headers,
                        json={"role_name": "helper-cat"},
                    )
                    console_config = client.get(
                        "/api/web/config",
                        headers=alpha_headers,
                    )
                    runtime = app.state.runtime
                    alpha_runtime = next(
                        item
                        for item in runtime.user_runtime_factory.cached_runtimes()
                        if item.user_id == "alpha@example.test"
                    )
                    alpha_provider_model = (
                        alpha_runtime.context.agent.provider.settings.model
                    )
                    alpha_provider_base_url = (
                        alpha_runtime.context.agent.provider.settings.base_url
                    )
                    alpha_provider_api_key = (
                        alpha_runtime.context.agent.provider.settings.api_key
                    )
                    activated_default = activate_split_model_profile(
                        client,
                        "a",
                        headers=alpha_headers,
                    )
                    deleted_bound_profile = delete_split_model_profile(
                        client,
                        "b",
                        headers=alpha_headers,
                    )
                    after_delete = client.get(
                        "/api/model-profiles",
                        headers=alpha_headers,
                    )

            self.assertEqual(200, updated_profile.status_code)
            self.assertEqual("role-bound-chat-model", updated_profile.json()["chat"]["model"])

            self.assertEqual(404, unknown_role.status_code)
            self.assertIn("Unknown role", unknown_role.json()["detail"])

            self.assertEqual(200, created_role.status_code)
            self.assertEqual("helper-cat", created_role.json()["name"])

            self.assertEqual(404, unknown_profile.status_code)
            self.assertIn("Unknown model profile", unknown_profile.json()["detail"])

            self.assertEqual(200, bound.status_code)
            self.assertEqual("b", bound.json()["model_profile_id"])

            self.assertEqual(200, binding_list.status_code)
            self.assertEqual({"helper-cat": "b"}, binding_list.json())

            self.assertEqual(403, beta_profiles.status_code)

            self.assertEqual(200, switched.status_code)
            self.assertEqual("helper-cat", switched.json()["role_name"])

            self.assertEqual(200, console_config.status_code)
            self.assertEqual(
                "a",
                console_config.json()["model_profiles"]["active_profile_id"],
            )
            self.assertEqual(
                {"helper-cat": "b"},
                console_config.json()["model_profiles"]["role_bindings"],
            )

            self.assertEqual("role-bound-chat-model", alpha_provider_model)
            self.assertEqual("http://role-bound.test/v1", alpha_provider_base_url)
            self.assertEqual("role-bound-key", alpha_provider_api_key)

            self.assertEqual(200, activated_default.status_code)
            self.assertEqual("a", activated_default.json()["active_profile_id"])

            self.assertEqual(200, deleted_bound_profile.status_code)
            self.assertNotIn(
                "b",
                [item["profile_id"] for item in deleted_bound_profile.json()["profiles"]],
            )
            self.assertNotIn(
                "helper-cat",
                after_delete.json()["role_bindings"],
            )
            self.assertNotIn(
                "b",
                [item["profile_id"] for item in after_delete.json()["profiles"]],
            )
            for canonical_store_name, collection_name in (
                ("llm_models.json", "models"),
                ("voice_profiles.json", "profiles"),
                ("live2d_models.json", "models"),
            ):
                stored_text = (alpha_storage / canonical_store_name).read_text(
                    encoding="utf-8",
                )
                stored_payload = json.loads(stored_text)
                self.assertNotIn("b", stored_payload[collection_name])
                self.assertNotIn("role-bound-key", stored_text)

    def test_character_owned_model_profile_binding_projects_without_legacy_binding(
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

            with TestClient(app) as client:
                updated_profile = update_split_model_profile(
                    client,
                    "b",
                    label="Migrated Binding LLM",
                    chat={
                        "provider": "private-litellm",
                        "model": "migrated-binding-model",
                        "base_url": "http://migrated-binding.test/v1",
                        "api_key": "migrated-binding-key",
                    },
                )
                created_role = client.post(
                    "/api/roles",
                    json={
                        "name": "Migrated Host",
                        "prompt": "# Migrated Host\n\nUse migrated binding.",
                    },
                )
                runtime = app.state.runtime
                runtime.character_profile_settings_service.set_model_profile_binding(
                    "migrated-host",
                    "b",
                )
                legacy_payload = runtime.model_profile_service.list_profiles()
                listed_profiles = client.get("/api/model-profiles")
                role_bindings = client.get("/api/model-profiles/role-bindings")
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": "migrated-host"},
                )
                web_config = client.get("/api/web/config")
                runtime_context = client.get("/api/sessions/default/runtime-context")
                stage_context = client.get("/api/stage/context?session_name=default")
                provider_settings = runtime.context.agent.provider.settings

            self.assertEqual(200, updated_profile.status_code)
            self.assertEqual(200, created_role.status_code)
            self.assertEqual({}, legacy_payload["role_bindings"])

            self.assertEqual(200, listed_profiles.status_code)
            self.assertEqual(
                {"migrated-host": "b"},
                listed_profiles.json()["role_bindings"],
            )
            self.assertEqual(200, role_bindings.status_code)
            self.assertEqual({"migrated-host": "b"}, role_bindings.json())

            self.assertEqual(200, switched.status_code)
            self.assertEqual("migrated-host", switched.json()["role_name"])
            self.assertEqual(200, web_config.status_code)
            self.assertEqual(
                {"migrated-host": "b"},
                web_config.json()["model_profiles"]["role_bindings"],
            )
            self.assertEqual(200, runtime_context.status_code)
            self.assertEqual(
                "b",
                runtime_context.json()["character"]["model_profile_id"],
            )
            self.assertEqual(
                "b",
                runtime_context.json()["character"]["effective_model_profile_id"],
            )
            self.assertEqual(
                "migrated-binding-model",
                runtime_context.json()["llm_model"]["model"],
            )
            self.assertEqual(200, stage_context.status_code)
            self.assertEqual("b", stage_context.json()["model_profile_id"])
            self.assertEqual("role_binding", stage_context.json()["model_profile_source"])
            self.assertEqual("migrated-binding-model", provider_settings.model)
            self.assertEqual("migrated-binding-key", provider_settings.api_key)

    def test_stage_context_exposes_current_role_and_safe_model_profile(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": "alpha@example.test",
                    "LLM_API_KEY": "base-key",
                    "LLM_MODEL": "base-chat-model",
                    "LLM_BASE_URL": "http://base-llm.test/v1",
                    "ECHOBOT_ASR_SHERPA_AUTO_DOWNLOAD": "false",
                    "ECHOBOT_VAD_SILERO_AUTO_DOWNLOAD": "false",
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
                    active_context = client.get(
                        "/api/stage/context?session_name=demo",
                        headers=alpha_headers,
                    )
                    updated_profile = update_split_model_profile(
                        client,
                        "b",
                        headers=alpha_headers,
                        label="Stage Voice",
                        chat={
                            "provider": "private-litellm",
                            "model": "stage-chat-model",
                            "base_url": "http://stage-model.test/v1",
                            "api_key": "stage-profile-secret",
                        },
                    )
                    created_role = client.post(
                        "/api/roles",
                        headers=alpha_headers,
                        json={
                            "name": "Stage Host",
                            "prompt": "# Stage Host\n\nSpeak clearly.",
                        },
                    )
                    bound = set_character_model_binding(
                        client,
                        "stage-host",
                        "b",
                        headers=alpha_headers,
                    )
                    switched = client.put(
                        "/api/sessions/demo/role",
                        headers=alpha_headers,
                        json={"role_name": "stage-host"},
                    )
                    bound_context = client.get(
                        "/api/stage/context?session_name=demo",
                        headers=alpha_headers,
                    )
                    beta_context = client.get(
                        "/api/stage/context?session_name=demo",
                        headers=beta_headers,
                    )

            self.assertEqual(200, active_context.status_code)
            self.assertEqual("demo", active_context.json()["session_name"])
            self.assertEqual("default", active_context.json()["role_name"])
            self.assertEqual("a", active_context.json()["model_profile_id"])
            self.assertEqual("Profile A", active_context.json()["model_profile_label"])
            self.assertEqual("active", active_context.json()["model_profile_source"])

            self.assertEqual(200, updated_profile.status_code)
            self.assertNotIn("api_key", updated_profile.json()["chat"])
            self.assertEqual(200, created_role.status_code)
            self.assertEqual(200, bound.status_code)
            self.assertEqual(200, switched.status_code)

            self.assertEqual(200, bound_context.status_code)
            self.assertEqual("demo", bound_context.json()["session_name"])
            self.assertEqual("stage-host", bound_context.json()["role_name"])
            self.assertEqual("b", bound_context.json()["model_profile_id"])
            self.assertEqual("Stage Voice", bound_context.json()["model_profile_label"])
            self.assertEqual("role_binding", bound_context.json()["model_profile_source"])
            self.assertNotIn("stage-profile-secret", json.dumps(bound_context.json()))

            self.assertEqual(200, beta_context.status_code)
            self.assertEqual("default", beta_context.json()["role_name"])
            self.assertEqual("a", beta_context.json()["model_profile_id"])
            self.assertEqual("active", beta_context.json()["model_profile_source"])

    def test_session_centered_admin_projection_apis_split_runtime_profiles(self) -> None:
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

            raw_channel_config = {
                "console": {"enabled": False, "allow_from": []},
                "telegram": {
                    "enabled": True,
                    "allow_from": ["12345"],
                    "mirror_to_stage": True,
                    "stage_session_name": "Telegram Live",
                    "bot_token": "telegram-projection-secret",
                    "proxy": "",
                    "reply_to_message": False,
                },
                "discord": {
                    "enabled": False,
                    "allow_from": ["discord-user"],
                    "mirror_to_stage": True,
                    "stage_session_name": "Discord Live",
                    "bot_token": "discord-projection-secret",
                    "webhook_url": "https://discord.com/api/webhooks/1/token",
                    "webhook_secret": "discord-webhook-projection-secret",
                    "application_id": "discord-app-id",
                    "guild_id": "discord-guild-id",
                },
                "qq": {
                    "enabled": False,
                    "allow_from": ["qq-user"],
                    "mirror_to_stage": False,
                    "app_id": "qq-app-id",
                    "client_secret": "qq-projection-secret",
                },
            }

            with TestClient(app) as client:
                web_config = client.get("/api/web/config")
                live2d_key = web_config.json()["live2d"]["models"][0]["selection_key"]
                updated_profile = update_split_model_profile(
                    client,
                    "b",
                    label="Session Runtime B",
                    chat={
                        "provider": "private-litellm",
                        "model": "session-chat-model",
                        "base_url": "http://session-llm.test/v1",
                        "temperature": 0.3,
                        "max_tokens": 1234,
                        "api_key": "session-chat-secret",
                    },
                    tts={
                        "provider": "openai-compatible",
                        "model": "session-tts-model",
                        "base_url": "http://session-tts.test/v1",
                        "voice": "session-voice",
                        "api_key": "session-tts-secret",
                    },
                    asr={
                        "provider": "openai-transcriptions",
                        "model": "session-stt-model",
                        "base_url": "http://session-stt.test/v1",
                        "language": "zh-TW",
                        "api_key": "session-stt-secret",
                    },
                    live2d={
                        "selection_key": live2d_key,
                    },
                )
                client.post(
                    "/api/roles",
                    json={
                        "name": "Session Host",
                        "prompt": "# Session Host\n\nUse session settings.",
                    },
                )
                set_character_model_binding(client, "session-host", "b")
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": "session-host"},
                )
                route_mode = client.put(
                    "/api/sessions/default/route-mode",
                    json={"route_mode": "chat_only"},
                )
                with patch.object(
                    TelegramChannel,
                    "start",
                    _start_ready_test_telegram,
                ):
                    client.put("/api/channels/config", json=raw_channel_config)

                llm_models = client.get("/api/llm-models")
                voice_models = client.get("/api/voice-models")
                live2d_models = client.get("/api/live2d-models")
                integrations = client.get("/api/channel-integrations")
                context = client.get("/api/sessions/default/runtime-context")

            self.assertEqual(200, updated_profile.status_code)
            self.assertEqual(200, switched.status_code)
            self.assertEqual(200, route_mode.status_code)

            self.assertEqual(200, llm_models.status_code)
            self.assertEqual("a", llm_models.json()["active_model_id"])
            llm_model = next(
                item for item in llm_models.json()["models"] if item["id"] == "b"
            )
            self.assertEqual("Session Runtime B", llm_model["name"])
            self.assertEqual("private-litellm", llm_model["provider"])
            self.assertEqual("session-chat-model", llm_model["model"])
            self.assertEqual("http://session-llm.test/v1", llm_model["base_url"])
            self.assertEqual(0.3, llm_model["temperature"])
            self.assertEqual(1234, llm_model["max_tokens"])
            self.assertTrue(llm_model["api_key_configured"])
            self.assertEqual("profile", llm_model["api_key_source"])
            self.assertNotIn("tts", llm_model)
            self.assertNotIn("asr", llm_model)

            self.assertEqual(200, voice_models.status_code)
            self.assertEqual("a", voice_models.json()["active_voice_profile_id"])
            voice_profile = next(
                item for item in voice_models.json()["profiles"] if item["id"] == "b"
            )
            self.assertEqual("Session Runtime B", voice_profile["name"])
            self.assertEqual("session-voice", voice_profile["tts"]["voice"])
            self.assertEqual("session-stt-model", voice_profile["stt"]["model"])
            self.assertEqual("zh-TW", voice_profile["stt"]["language"])
            self.assertTrue(voice_profile["tts"]["api_key_configured"])
            self.assertTrue(voice_profile["stt"]["api_key_configured"])

            self.assertEqual(200, live2d_models.status_code)
            self.assertEqual("a", live2d_models.json()["active_live2d_model_id"])
            live2d_profile = next(
                item for item in live2d_models.json()["models"] if item["id"] == "b"
            )
            self.assertEqual("Session Runtime B", live2d_profile["name"])
            self.assertEqual(live2d_key, live2d_profile["selection_key"])
            self.assertTrue(live2d_profile["available"])

            self.assertEqual(200, integrations.status_code)
            telegram = next(
                item for item in integrations.json()["integrations"] if item["id"] == "telegram"
            )
            self.assertEqual("telegram", telegram["type"])
            self.assertTrue(telegram["enabled"])
            self.assertTrue(telegram["configured"])
            self.assertEqual("telegram-live", telegram["stage_session_name"])
            self.assertTrue(telegram["config"]["bot_token_configured"])
            self.assertEqual("", telegram["config"]["bot_token"])
            integration_text = json.dumps(integrations.json())
            self.assertNotIn("telegram-projection-secret", integration_text)
            self.assertNotIn("discord-projection-secret", integration_text)
            self.assertNotIn("discord-webhook-projection-secret", integration_text)
            self.assertNotIn("qq-projection-secret", integration_text)

            self.assertEqual(200, context.status_code)
            self.assertEqual("default", context.json()["session_name"])
            self.assertEqual("session-host", context.json()["role_name"])
            self.assertEqual("chat_only", context.json()["route_mode"])
            self.assertEqual("session-host", context.json()["character"]["name"])
            self.assertEqual("b", context.json()["character"]["effective_model_profile_id"])
            self.assertEqual("session-chat-model", context.json()["llm_model"]["model"])
            self.assertEqual("session-voice", context.json()["voice_profile"]["tts"]["voice"])
            self.assertEqual(live2d_key, context.json()["live2d_model"]["selection_key"])
            self.assertTrue(context.json()["live2d_model"]["model_url"].endswith(".model3.json"))
            self.assertIsNone(context.json()["channel"])
            context_text = json.dumps(context.json())
            self.assertNotIn("session-chat-secret", context_text)
            self.assertNotIn("session-tts-secret", context_text)
            self.assertNotIn("session-stt-secret", context_text)

    def test_console_runtime_overrides_update_stage_context_without_persisting_admin_profiles(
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

            with TestClient(app) as client:
                web_config = client.get("/api/web/config")
                live2d_key = web_config.json()["live2d"]["models"][0]["selection_key"]
                profile = update_split_model_profile(
                    client,
                    "b",
                    label="Console Preview B",
                    chat={
                        "provider": "litellm",
                        "model": "admin-profile-chat",
                        "base_url": "http://admin-profile.test/v1",
                        "api_key": "admin-profile-secret",
                    },
                    tts={
                        "provider": "openai-compatible",
                        "model": "admin-profile-tts",
                        "voice": "admin-profile-voice",
                    },
                    asr={
                        "provider": "openai-transcriptions",
                        "model": "admin-profile-asr",
                    },
                    live2d={
                        "selection_key": live2d_key,
                    },
                )
                applied = client.put(
                    "/api/sessions/default/runtime-overrides",
                    json={
                        "model_profile_id": "b",
                        "llm_model_id": "b",
                        "voice_profile_id": "b",
                        "live2d_model_id": "b",
                        "tts": {
                            "provider": "edge",
                            "voice": "zh-TW-HsiaoChenNeural",
                        },
                        "asr": {
                            "provider": "fake-asr",
                        },
                        "live2d": {
                            "selection_key": live2d_key,
                        },
                        "stage": {
                            "background": {
                                "key": "unit-background",
                                "label": "Unit Background",
                                "url": "/api/web/stage/backgrounds/unit-background.png",
                                "kind": "uploaded",
                                "transform": {
                                    "positionX": 32,
                                    "positionY": 64,
                                    "scale": 125,
                                },
                            },
                        },
                    },
                )
                context = client.get("/api/sessions/default/runtime-context")
                stored_profile = client.get("/api/model-profiles/b")
                unknown = client.put(
                    "/api/sessions/default/runtime-overrides",
                    json={"model_profile_id": "missing-profile"},
                )

            self.assertEqual(200, profile.status_code)
            self.assertEqual(200, applied.status_code)
            self.assertEqual("admin-profile-chat", applied.json()["llm_model"]["model"])
            self.assertEqual("edge", applied.json()["voice_profile"]["tts"]["provider"])
            self.assertEqual(
                "zh-TW-HsiaoChenNeural",
                applied.json()["voice_profile"]["tts"]["voice"],
            )
            self.assertEqual("fake-asr", applied.json()["voice_profile"]["stt"]["provider"])
            self.assertEqual(live2d_key, applied.json()["live2d_model"]["selection_key"])
            self.assertEqual(
                "unit-background",
                applied.json()["stage"]["background"]["key"],
            )
            self.assertEqual(
                125,
                applied.json()["stage"]["background"]["transform"]["scale"],
            )

            self.assertEqual(200, context.status_code)
            self.assertEqual(
                "zh-TW-HsiaoChenNeural",
                context.json()["voice_profile"]["tts"]["voice"],
            )
            self.assertEqual(
                "/api/web/stage/backgrounds/unit-background.png",
                context.json()["stage"]["background"]["url"],
            )

            self.assertEqual(200, stored_profile.status_code)
            self.assertEqual("admin-profile-voice", stored_profile.json()["tts"]["voice"])
            self.assertEqual("openai-compatible", stored_profile.json()["tts"]["provider"])
            self.assertEqual("openai-transcriptions", stored_profile.json()["asr"]["provider"])
            self.assertEqual("admin-profile-chat", stored_profile.json()["chat"]["model"])
            stored_profile_text = json.dumps(stored_profile.json())
            self.assertNotIn("zh-TW-HsiaoChenNeural", stored_profile_text)
            self.assertNotIn("fake-asr", stored_profile_text)
            self.assertNotIn("unit-background", stored_profile_text)
            self.assertNotIn("admin-profile-secret", json.dumps(context.json()))

            self.assertEqual(404, unknown.status_code)
            self.assertIn("Unknown model profile", unknown.json()["detail"])

    def test_llm_model_smoke_uses_openai_compatible_profile_without_returning_secret(
        self,
    ) -> None:
        async def fake_generate(self, messages, **kwargs):
            del self, messages, kwargs
            return LLMResponse(
                message=LLMMessage(role="assistant", content="pong"),
                model="local-litellm-alias",
            )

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
                "echobot.app.routers.model_profiles.OpenAICompatibleProvider.generate",
                fake_generate,
            ):
                with TestClient(app) as client:
                    update_split_model_profile(
                        client,
                        "b",
                        label="Local LiteLLM",
                        chat={
                            "provider": "litellm",
                            "model": "local/echo",
                            "base_url": "http://127.0.0.1:4000/v1",
                            "api_key": "local-litellm-secret",
                        },
                    )
                    smoke = client.post("/api/llm-models/b/smoke")

            self.assertEqual(200, smoke.status_code)
            self.assertTrue(smoke.json()["ok"])
            self.assertEqual("ready", smoke.json()["status"])
            self.assertEqual("litellm", smoke.json()["provider"])
            self.assertEqual("local-litellm-alias", smoke.json()["model"])
            smoke_text = json.dumps(smoke.json())
            self.assertNotIn("local-litellm-secret", smoke_text)

    def test_runtime_model_repositories_keep_domain_updates_in_canonical_stores(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir) / ".echobot"
            model_profiles = ModelProfileService(storage_root)
            llm_repository = LLMModelRepository(model_profiles)
            voice_repository = VoiceModelRepository(model_profiles)
            live2d_repository = Live2DModelRepository(model_profiles)

            llm_profile = llm_repository.create(name="Repo LLM")
            llm_profile = llm_repository.update(
                llm_profile["profile_id"],
                {
                    "provider": "litellm",
                    "model": "repo-chat",
                    "base_url": "http://repo-chat.test/v1",
                    "api_key": "repo-chat-secret",
                },
            )
            llm_repository.activate(llm_profile["profile_id"])

            voice_profile = voice_repository.create(name="Repo Voice")
            voice_profile = voice_repository.update(
                voice_profile["profile_id"],
                {
                    "tts": {
                        "provider": "openai-compatible",
                        "model": "repo-tts",
                        "voice": "repo-voice",
                        "api_key": "repo-tts-secret",
                    },
                    "stt": {
                        "provider": "openai-transcriptions",
                        "model": "repo-stt",
                        "language": "zh-TW",
                        "api_key": "repo-stt-secret",
                    },
                },
            )
            voice_repository.activate(voice_profile["profile_id"])

            live2d_profile = live2d_repository.create(name="Repo Live2D")
            live2d_profile = live2d_repository.update(
                live2d_profile["profile_id"],
                {"selection_key": "repo-live2d"},
            )
            payload = llm_repository.list_payload()
            voice_payload = voice_repository.list_payload()
            live2d_payload = live2d_repository.list_payload()
            runtime_llm = llm_repository.get_runtime_profile(llm_profile["profile_id"])
            runtime_voice = voice_repository.active_runtime_profile()
            llm_store_text = (storage_root / "llm_models.json").read_text(
                encoding="utf-8",
            )
            voice_store_text = (storage_root / "voice_profiles.json").read_text(
                encoding="utf-8",
            )
            live2d_store_text = (storage_root / "live2d_models.json").read_text(
                encoding="utf-8",
            )

            self.assertEqual("repo-chat", llm_profile["chat"]["model"])
            self.assertEqual("litellm", llm_profile["chat"]["provider"])
            self.assertTrue(llm_profile["chat"]["api_key_configured"])
            self.assertNotIn("api_key", llm_profile["chat"])

            self.assertEqual("repo-tts", voice_profile["tts"]["model"])
            self.assertEqual("repo-stt", voice_profile["asr"]["model"])
            self.assertEqual("zh-TW", voice_profile["asr"]["language"])
            self.assertTrue(voice_profile["tts"]["api_key_configured"])
            self.assertTrue(voice_profile["asr"]["api_key_configured"])

            self.assertEqual("repo-live2d", live2d_profile["live2d"]["selection_key"])
            self.assertEqual(llm_profile["profile_id"], payload["active_profile_id"])
            self.assertTrue(
                any(
                    item["profile_id"] == voice_profile["profile_id"]
                    for item in voice_payload["profiles"]
                ),
            )
            self.assertTrue(
                any(
                    item["profile_id"] == live2d_profile["profile_id"]
                    for item in live2d_payload["profiles"]
                ),
            )
            self.assertEqual("repo-chat-secret", runtime_llm["chat"]["api_key"])
            self.assertEqual("repo-tts-secret", runtime_voice["tts"]["api_key"])
            self.assertEqual("repo-stt-secret", runtime_voice["asr"]["api_key"])
            self.assertFalse((storage_root / "model_profiles.json").exists())
            self.assertNotIn("repo-chat-secret", llm_store_text)
            self.assertNotIn("repo-tts-secret", voice_store_text)
            self.assertNotIn("repo-stt-secret", voice_store_text)
            self.assertIn("repo-live2d", live2d_store_text)

    def test_split_runtime_model_domain_endpoints_crud_without_returning_secrets(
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

            with TestClient(app) as client:
                live2d_key = client.get("/api/web/config").json()["live2d"]["models"][0]["selection_key"]
                llm = client.post(
                    "/api/llm-models",
                    json={"name": "Domain LLM", "source_model_id": "a"},
                )
                llm_update = client.patch(
                    f"/api/llm-models/{llm.json()['id']}",
                    json={
                        "name": "Domain LLM Updated",
                        "provider": "litellm",
                        "model": "domain-chat",
                        "base_url": "http://domain-chat.test/v1",
                        "api_key": "domain-chat-secret",
                    },
                )
                llm_activate = client.post(f"/api/llm-models/{llm.json()['id']}/activate")
                voice = client.post(
                    "/api/voice-models",
                    json={"name": "Domain Voice", "source_profile_id": "a"},
                )
                voice_update = client.patch(
                    f"/api/voice-models/{voice.json()['id']}",
                    json={
                        "name": "Domain Voice Updated",
                        "tts": {
                            "provider": "openai-compatible",
                            "model": "domain-tts",
                            "voice": "domain-voice",
                            "api_key": "domain-tts-secret",
                        },
                        "stt": {
                            "provider": "openai-transcriptions",
                            "model": "domain-stt",
                            "language": "zh-TW",
                            "api_key": "domain-stt-secret",
                        },
                    },
                )
                voice_active = client.post(
                    "/api/voice-models",
                    json={"name": "Domain Voice Active", "source_profile_id": "a"},
                )
                live2d = client.post(
                    "/api/live2d-models",
                    json={"name": "Domain Live2D", "source_model_id": "a"},
                )
                live2d_update = client.patch(
                    f"/api/live2d-models/{live2d.json()['id']}",
                    json={
                        "name": "Domain Live2D Updated",
                        "selection_key": live2d_key,
                    },
                )
                llm_models = client.get("/api/llm-models")
                voice_models = client.get("/api/voice-models")
                live2d_models = client.get("/api/live2d-models")
                model_profiles = client.get("/api/model-profiles")
                voice_activate = client.post(
                    f"/api/voice-models/{voice_active.json()['id']}/activate",
                )
                live2d_activate = client.post(f"/api/live2d-models/{live2d.json()['id']}/activate")
                deleted_voice = client.delete(f"/api/voice-models/{voice.json()['id']}")
                llm_after_voice_delete = client.get("/api/llm-models")
                live2d_after_voice_delete = client.get("/api/live2d-models")

            self.assertEqual(200, llm.status_code)
            self.assertEqual("domain-llm", llm.json()["id"])
            self.assertEqual(200, llm_update.status_code)
            self.assertEqual("Domain LLM Updated", llm_update.json()["name"])
            self.assertEqual("litellm", llm_update.json()["provider"])
            self.assertEqual("domain-chat", llm_update.json()["model"])
            self.assertTrue(llm_update.json()["api_key_configured"])
            self.assertNotIn("tts", llm_update.json())
            self.assertNotIn("asr", llm_update.json())
            self.assertNotIn("domain-chat-secret", json.dumps(llm_update.json()))

            self.assertEqual(200, llm_activate.status_code)
            self.assertEqual("domain-llm", llm_activate.json()["active_model_id"])
            self.assertEqual("domain-llm", model_profiles.json()["active_profile_id"])

            self.assertEqual(200, voice_update.status_code)
            self.assertEqual("Domain Voice Updated", voice_update.json()["name"])
            self.assertEqual("domain-voice", voice_update.json()["tts"]["voice"])
            self.assertEqual("domain-stt", voice_update.json()["stt"]["model"])
            voice_text = json.dumps(voice_update.json())
            self.assertNotIn("domain-tts-secret", voice_text)
            self.assertNotIn("domain-stt-secret", voice_text)

            self.assertEqual(200, live2d_update.status_code)
            self.assertEqual("Domain Live2D Updated", live2d_update.json()["name"])
            self.assertEqual(live2d_key, live2d_update.json()["selection_key"])
            self.assertTrue(live2d_update.json()["available"])

            self.assertEqual(200, llm_models.status_code)
            self.assertTrue(
                any(item["id"] == "domain-llm" for item in llm_models.json()["models"]),
            )
            self.assertEqual(200, voice_models.status_code)
            self.assertTrue(
                any(item["id"] == "domain-voice" for item in voice_models.json()["profiles"]),
            )
            self.assertEqual(200, live2d_models.status_code)
            self.assertTrue(
                any(item["id"] == "domain-live2d" for item in live2d_models.json()["models"]),
            )
            self.assertEqual(200, deleted_voice.status_code)
            self.assertFalse(
                any(item["id"] == "domain-voice" for item in deleted_voice.json()["profiles"]),
            )
            self.assertEqual(200, voice_activate.status_code)
            self.assertEqual("domain-voice-active", voice_activate.json()["active_voice_profile_id"])
            self.assertEqual(200, live2d_activate.status_code)
            self.assertEqual("domain-live2d", live2d_activate.json()["active_live2d_model_id"])
            self.assertTrue(
                any(item["id"] == "domain-llm" for item in llm_after_voice_delete.json()["models"]),
            )
            self.assertTrue(
                any(item["id"] == "domain-live2d" for item in live2d_after_voice_delete.json()["models"]),
            )
