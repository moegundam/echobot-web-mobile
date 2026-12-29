"""Tests for the read-only setup projection on the admin home page."""

import asyncio
from types import SimpleNamespace

from fastapi.testclient import TestClient

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.app.services.admin_overview import admin_overview
from echobot.runtime.sessions import SessionInfo
from test_session_efficiency import make_app


class _Sessions:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    async def list_sessions(self):
        self.calls += 1
        return self.rows


def _row(name, *, messages=0, updated_at="2026-12-23T00:00:00+00:00", role="default"):
    return SessionInfo(
        name=name,
        message_count=messages,
        updated_at=updated_at,
        metadata={"role_name": role},
    )


async def _overview(rows, profile_payload):
    sessions = _Sessions(rows)
    runtime = SimpleNamespace(
        session_service=sessions,
        context=SimpleNamespace(memory_support=None, approval_store=None, role_registry=None),
        model_profile_service=SimpleNamespace(list_profiles=lambda: profile_payload),
        llm_model_service=None,
        voice_model_service=None,
        live2d_model_service=None,
    )
    return await admin_overview(runtime), sessions.calls


def _profile(model="guide-model", bindings=None):
    return {
        "active_profile_id": "active",
        "role_bindings": bindings or {},
        "profiles": [{
            "profile_id": "active",
            "label": "Guide",
            "chat": {"model": model},
            "tts": {},
        }],
    }


def test_setup_progress_prioritizes_a_real_recent_conversation_once():
    payload, calls = asyncio.run(_overview([
        _row("old-chat", messages=2, updated_at="2026-12-20T00:00:00+00:00", role="reader"),
        _row("new-chat", messages=1, updated_at="2026-12-22T00:00:00+00:00", role="writer"),
        _row("default", messages=0, updated_at="2026-12-23T00:00:00+00:00"),
    ], _profile()))

    assert calls == 1
    assert payload["setup"] == {
        "step": "resume",
        "session": {
            "name": "new-chat", "role_name": "writer", "message_count": 1,
            "updated_at": "2026-12-22T00:00:00+00:00",
        },
    }


def test_setup_progress_distinguishes_model_character_session_and_chat():
    cases = [
        ([], {"active_profile_id": "", "role_bindings": {}, "profiles": []}, "model", None),
        ([], _profile(), "character", None),
        ([], _profile(bindings={"reader": "active"}), "session", None),
        ([_row("workspace", updated_at="2026-12-22T00:00:00+00:00")], _profile(), "chat", "workspace"),
    ]
    for rows, profile, step, session_name in cases:
        payload, calls = asyncio.run(_overview(rows, profile))
        assert calls == 1
        assert payload["setup"]["step"] == step
        if session_name is None:
            assert payload["setup"]["session"] is None
        else:
            assert payload["setup"]["session"]["name"] == session_name


def test_setup_progress_returns_unknown_when_required_projection_fails(monkeypatch):
    async def unavailable(_runtime):
        raise RuntimeError("fixture profile failure")

    monkeypatch.setattr("echobot.app.services.admin_overview.model_profiles_payload", unavailable)
    payload, calls = asyncio.run(_overview([_row("workspace")], _profile()))

    assert calls == 1
    assert payload["profile"] is None
    assert payload["setup"] is None


def test_overview_setup_stays_admin_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "admin@example.test")
    monkeypatch.setenv("ECHOBOT_OPERATOR_ALLOWLIST", "operator@example.test")
    header = DEFAULT_TRUSTED_USER_HEADER
    with TestClient(make_app(tmp_path)) as client:
        admin = client.get("/api/admin/overview", headers={header: "admin@example.test"})
        operator = client.get("/api/admin/overview", headers={header: "operator@example.test"})
        user = client.get("/api/admin/overview", headers={header: "user@example.test"})

    assert admin.status_code == 200
    assert admin.json()["setup"] == {"step": "model", "session": None}
    assert operator.status_code == 403
    assert user.status_code == 403
