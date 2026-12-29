"""Characterize the admin projections before guided-home changes."""

import asyncio
from unittest.mock import patch

from fastapi.testclient import TestClient

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.app.services.admin_overview import admin_overview
from echobot.models import LLMMessage
from echobot.orchestration import set_role_name
from test_session_efficiency import make_app


def _headers(user_id: str) -> dict[str, str]:
    return {DEFAULT_TRUSTED_USER_HEADER: user_id}


def test_overview_characterizes_an_untouched_default_session_as_empty(tmp_path):
    """The runtime creates ``default`` before a person has started a chat."""
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/api/sessions/current").status_code == 200
        response = client.get("/api/admin/overview")

    assert response.status_code == 200
    payload = response.json()
    assert payload["recent"] == [{
        "name": "default",
        "message_count": 0,
        "role_name": "default",
        "updated_at": payload["recent"][0]["updated_at"],
    }]
    assert payload["profile"] == {"model": "", "voice": ""}


def test_overview_keeps_recent_order_and_safe_role_binding_summary(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        store = client.app.state.runtime.context.session_store
        earlier = store.create_session("earlier")
        earlier.history.append(LLMMessage(role="user", content="older"))
        earlier.metadata = set_role_name(earlier.metadata, "reader")
        store.save_session(earlier)
        later = store.create_session("later")
        later.history.extend([
            LLMMessage(role="user", content="latest"),
            LLMMessage(role="assistant", content="answer"),
        ])
        later.metadata = set_role_name(later.metadata, "writer")
        store.save_session(later)

        response = client.get("/api/admin/overview")

    assert response.status_code == 200
    recent = response.json()["recent"]
    assert [row["name"] for row in recent[:2]] == ["later", "earlier"]
    assert recent[0] == {
        "name": "later", "message_count": 2, "role_name": "writer",
        "updated_at": recent[0]["updated_at"],
    }
    assert recent[1] == {
        "name": "earlier", "message_count": 1, "role_name": "reader",
        "updated_at": recent[1]["updated_at"],
    }
    assert "history" not in response.text and "latest" not in response.text


def test_admin_search_is_limited_and_admin_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "admin@example.test")
    monkeypatch.setenv("ECHOBOT_OPERATOR_ALLOWLIST", "operator@example.test")
    with TestClient(make_app(tmp_path)) as client:
        for number in range(9):
            assert client.post(
                "/api/sessions", headers=_headers("admin@example.test"),
                json={"name": f"guide-{number}"},
            ).status_code == 200

        response = client.get(
            "/api/admin/search", params={"q": "GUIDE"},
            headers=_headers("admin@example.test"),
        )
        operator = client.get("/api/admin/search?q=guide", headers=_headers("operator@example.test"))
        user = client.get("/api/admin/search?q=guide", headers=_headers("user@example.test"))

    assert response.status_code == 200
    payload = response.json()
    assert payload["partial"] is True
    assert len([item for item in payload["items"] if item["type"] == "session"]) == 8
    assert {item["name"] for item in payload["items"]} <= {f"guide-{number}" for number in range(9)}
    assert operator.status_code == 403
    assert user.status_code == 403


def test_overview_degrades_a_failed_projection_to_unknown(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        runtime = client.app.state.runtime

        async def unavailable():
            raise RuntimeError("fixture-only failure")

        with patch.object(runtime.session_service, "list_sessions", side_effect=unavailable) as failed:
            # Dashboard errors must not cause a second read of the same store.
            payload = asyncio.run(admin_overview(runtime))

    failed.assert_awaited_once_with()
    assert payload["setup"] is None
    assert payload["recent"] is None
    assert payload["profile"] == {"model": "", "voice": ""}
