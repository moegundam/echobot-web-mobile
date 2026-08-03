from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.app.services import user_scoped_runtime
from echobot.app.services.session_turn_runtime import (
    resolve_session_turn_runtime,
)
from echobot.runtime.bootstrap import RuntimeOptions

from test_app_api import build_test_context


BRIDGE_TOKEN = "bridge-policy-test-token-0123456789abcdef"
TARGET_USER = "alpha@example.test"
OTHER_USER = "beta@example.test"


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


@contextmanager
def _bridge_environment(*, allowed_targets: str = TARGET_USER):
    names = (
        "ECHOBOT_TRUSTED_USER_HEADER_ENABLED",
        "ECHOBOT_TRUSTED_USER_REQUIRED",
        "ECHOBOT_OPERATOR_ALLOWLIST",
        "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN",
        "ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS",
        "ECHOBOT_OPENWEBUI_OPERATOR_AGENT_ENABLED",
    )
    previous = {name: os.environ.get(name) for name in names}
    os.environ.update(
        {
            "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
            "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
            "ECHOBOT_OPERATOR_ALLOWLIST": TARGET_USER,
            "ECHOBOT_OPENWEBUI_BRIDGE_TOKEN": BRIDGE_TOKEN,
            "ECHOBOT_OPENWEBUI_ALLOWED_TARGET_USERS": allowed_targets,
            "ECHOBOT_OPENWEBUI_OPERATOR_AGENT_ENABLED": "false",
        }
    )
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {BRIDGE_TOKEN}",
        DEFAULT_TRUSTED_USER_HEADER: "operator@example.test",
    }


def test_private_session_bridge_chat_resolves_session_runtime_policy() -> None:
    """The bridge must reach the same session-policy resolver as normal chat."""
    with TemporaryDirectory() as temp_dir, _bridge_environment():
        workspace = Path(temp_dir)
        with TestClient(_build_app(workspace)) as client:
            created = client.get(
                "/api/sessions/current",
                headers={DEFAULT_TRUSTED_USER_HEADER: TARGET_USER},
            )
            assert created.status_code == 200
            override = client.put(
                "/api/sessions/default/runtime-overrides",
                headers={DEFAULT_TRUSTED_USER_HEADER: TARGET_USER},
                json={"privacy_mode": True},
            )
            assert override.status_code == 200

            seen_policies = []
            original = resolve_session_turn_runtime

            async def record_policy(runtime, session_name: str, role_name: str):
                resolved = await original(runtime, session_name, role_name)
                seen_policies.append(resolved.policy)
                return resolved

            with patch.object(
                user_scoped_runtime,
                "resolve_session_turn_runtime",
                side_effect=record_policy,
            ):
                response = client.post(
                    "/api/openwebui/chat",
                    headers=_headers(),
                    json={
                        "target_user_id": TARGET_USER,
                        "session_name": "default",
                        "prompt": "policy probe",
                    },
                )

        assert response.status_code == 200
        assert seen_policies, "bridge chat did not resolve a session runtime"
        assert all(policy.privacy_mode for policy in seen_policies)


def test_bridge_force_agent_is_rejected_when_operator_agent_is_disabled() -> None:
    with TemporaryDirectory() as temp_dir, _bridge_environment():
        with TestClient(_build_app(Path(temp_dir))) as client:
            response = client.post(
                "/api/openwebui/chat",
                headers=_headers(),
                json={
                    "target_user_id": TARGET_USER,
                    "session_name": "default",
                    "prompt": "try agent route",
                    "route_mode": "force_agent",
                },
            )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "Open WebUI operator-agent mode is disabled"
    )


def test_bridge_target_user_cannot_cross_allowlist_boundary() -> None:
    with TemporaryDirectory() as temp_dir, _bridge_environment():
        with TestClient(_build_app(Path(temp_dir))) as client:
            response = client.post(
                "/api/openwebui/chat",
                headers=_headers(),
                json={
                    "target_user_id": OTHER_USER,
                    "session_name": "default",
                    "prompt": "cross-user probe",
                },
            )

    assert response.status_code == 403
    assert response.json()["detail"] == "target_user_id is not allowed"


def test_stage_event_does_not_trigger_server_side_tts() -> None:
    with TemporaryDirectory() as temp_dir, _bridge_environment():
        with patch(
            "echobot.tts.service.TTSService.synthesize",
            new_callable=AsyncMock,
        ) as synthesize:
            with TestClient(_build_app(Path(temp_dir))) as client:
                response = client.post(
                    "/api/openwebui/stage/events",
                    headers=_headers(),
                    json={
                        "target_user_id": TARGET_USER,
                        "session_name": "default",
                        "text": "stage-only event",
                    },
                )

        assert response.status_code == 200
        synthesize.assert_not_awaited()
