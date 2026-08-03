from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.runtime.bootstrap import RuntimeOptions
from test_app_api import build_test_context


def _build_app(workspace: Path):
    return create_app(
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


def test_operator_and_admin_privacy_override_is_session_scoped() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        with _trusted_user_environment():
            app = _build_app(workspace)

        operator_headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
        admin_headers = {DEFAULT_TRUSTED_USER_HEADER: "admin@example.test"}

        with TestClient(app) as client:
            client.get("/api/sessions/current", headers=operator_headers)
            client.get("/api/sessions/current", headers=admin_headers)
            catalog_before = client.get("/api/llm-models", headers=admin_headers)
            assert catalog_before.status_code == 200
            catalog_paths_before = {
                path.relative_to(workspace): path.read_bytes()
                for path in (workspace / ".echobot").rglob("*.json")
                if path.name
                in {
                    "model_profiles.json",
                    "model_profile_secrets.json",
                    "llm_models.json",
                    "llm_model_secrets.json",
                    "voice_profiles.json",
                    "voice_profile_secrets.json",
                    "live2d_models.json",
                    "live2d_model_secrets.json",
                }
            }

            operator_update = client.put(
                "/api/sessions/default/runtime-overrides",
                headers=operator_headers,
                json={"privacy_mode": True},
            )
            assert operator_update.status_code == 200
            assert operator_update.json()["privacy_mode"] is True

            operator_context = client.get(
                "/api/sessions/default/runtime-context",
                headers=operator_headers,
            )
            assert operator_context.status_code == 200
            assert operator_context.json()["privacy_mode"] is True

            admin_update = client.put(
                "/api/sessions/default/runtime-overrides",
                headers=admin_headers,
                json={"privacy_mode": True},
            )
            assert admin_update.status_code == 200
            assert admin_update.json()["privacy_mode"] is True

            admin_context = client.get(
                "/api/sessions/default/runtime-context",
                headers=admin_headers,
            )
            assert admin_context.status_code == 200
            assert admin_context.json()["privacy_mode"] is True

            catalog_after = client.get("/api/llm-models", headers=admin_headers)

        assert catalog_after.status_code == 200
        assert catalog_after.json() == catalog_before.json()
        catalog_paths_after = {
            path.relative_to(workspace): path.read_bytes()
            for path in (workspace / ".echobot").rglob("*.json")
            if path.name
            in {
                "model_profiles.json",
                "model_profile_secrets.json",
                "llm_models.json",
                "llm_model_secrets.json",
                "voice_profiles.json",
                "voice_profile_secrets.json",
                "live2d_models.json",
                "live2d_model_secrets.json",
            }
        }
        assert catalog_paths_after == catalog_paths_before


def test_privacy_override_rejects_non_boolean_values() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        with _trusted_user_environment():
            app = _build_app(workspace)

        headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
        with TestClient(app) as client:
            response = client.put(
                "/api/sessions/default/runtime-overrides",
                headers=headers,
                json={"privacy_mode": "true"},
            )

        assert response.status_code == 422


def test_privacy_policy_survives_user_runtime_restart() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
        with _trusted_user_environment():
            first_app = _build_app(workspace)
        with TestClient(first_app) as client:
            created = client.get("/api/sessions/current", headers=headers)
            assert created.status_code == 200
            updated = client.put(
                "/api/sessions/default/runtime-overrides",
                headers=headers,
                json={"privacy_mode": True},
            )
            assert updated.status_code == 200

        with _trusted_user_environment():
            restarted_app = _build_app(workspace)
        with TestClient(restarted_app) as client:
            restored = client.get(
                "/api/sessions/default/runtime-context",
                headers=headers,
            )

        assert restored.status_code == 200
        assert restored.json()["privacy_mode"] is True


def test_privacy_policy_follows_rename_and_is_removed_on_delete() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
        with _trusted_user_environment():
            app = _build_app(workspace)

        with TestClient(app) as client:
            created = client.post(
                "/api/sessions",
                headers=headers,
                json={"name": "private-old"},
            )
            assert created.status_code == 200
            updated = client.put(
                "/api/sessions/private-old/runtime-overrides",
                headers=headers,
                json={"privacy_mode": True},
            )
            assert updated.status_code == 200

            renamed = client.patch(
                "/api/sessions/private-old",
                headers=headers,
                json={"name": "private-new"},
            )
            assert renamed.status_code == 200
            renamed_context = client.get(
                "/api/sessions/private-new/runtime-context",
                headers=headers,
            )
            assert renamed_context.status_code == 200
            assert renamed_context.json()["privacy_mode"] is True

            deleted = client.delete(
                "/api/sessions/private-new",
                headers=headers,
            )
            assert deleted.status_code == 200
            recreated = client.post(
                "/api/sessions",
                headers=headers,
                json={"name": "private-new"},
            )
            assert recreated.status_code == 200
            recreated_context = client.get(
                "/api/sessions/private-new/runtime-context",
                headers=headers,
            )

        assert recreated_context.status_code == 200
        assert recreated_context.json()["privacy_mode"] is False


def test_session_rename_rolls_back_when_policy_move_fails() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        headers = {DEFAULT_TRUSTED_USER_HEADER: "operator@example.test"}
        with _trusted_user_environment():
            app = _build_app(workspace)

        with TestClient(app) as client:
            assert client.post(
                "/api/sessions",
                headers=headers,
                json={"name": "rollback-old"},
            ).status_code == 200
            assert client.put(
                "/api/sessions/rollback-old/runtime-overrides",
                headers=headers,
                json={"privacy_mode": True},
            ).status_code == 200

            with (
                patch(
                    "echobot.app.services.session_runtime_overrides."
                    "SessionRuntimeOverrideService.rename_override",
                    side_effect=OSError("simulated policy write failure"),
                ),
                pytest.raises(OSError, match="policy write failure"),
            ):
                client.patch(
                    "/api/sessions/rollback-old",
                    headers=headers,
                    json={"name": "rollback-new"},
                )

            old_session = client.get(
                "/api/sessions/rollback-old",
                headers=headers,
            )
            new_session = client.get(
                "/api/sessions/rollback-new",
                headers=headers,
            )
            old_context = client.get(
                "/api/sessions/rollback-old/runtime-context",
                headers=headers,
            )

        assert old_session.status_code == 200
        assert new_session.status_code == 404
        assert old_context.status_code == 200
        assert old_context.json()["privacy_mode"] is True


class _trusted_user_environment:
    def __enter__(self):
        self._old = {
            key: os.environ.get(key)
            for key in (
                "ECHOBOT_TRUSTED_USER_HEADER_ENABLED",
                "ECHOBOT_TRUSTED_USER_REQUIRED",
                "ECHOBOT_ADMIN_ALLOWLIST",
                "ECHOBOT_OPERATOR_ALLOWLIST",
            )
        }
        os.environ.update(
            {
                "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                "ECHOBOT_ADMIN_ALLOWLIST": "admin@example.test",
                "ECHOBOT_OPERATOR_ALLOWLIST": "operator@example.test",
            }
        )

    def __exit__(self, exc_type, exc_value, traceback):
        for key, value in self._old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        return False
