"""Role and privacy contracts with synthetic trusted identities on disposable data."""
import re

import pytest
from fastapi.testclient import TestClient

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.app import create_app
from echobot.runtime.bootstrap import RuntimeOptions
from app_api_fixtures import build_approval_test_context, build_test_tts_service, build_test_asr_service
from test_session_efficiency import make_app


def headers(role):
    return {DEFAULT_TRUSTED_USER_HEADER: f"{role}@example.test"} if role else {}


def configure(monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "admin@example.test,second@example.test")
    monkeypatch.setenv("ECHOBOT_OPERATOR_ALLOWLIST", "operator@example.test")


@pytest.fixture
def private_client(tmp_path, monkeypatch):
    configure(monkeypatch)
    app = create_app(
        runtime_options=RuntimeOptions(workspace=tmp_path, no_skills=True, no_memory=True, no_heartbeat=True),
        channel_config_path=tmp_path / ".echobot" / "channels.json",
        context_builder=build_approval_test_context,
        tts_service_builder=build_test_tts_service,
        asr_service_builder=build_test_asr_service,
    )
    with TestClient(app) as client:
        yield client


def test_unavailable_approval_store_is_not_a_successful_empty_queue(tmp_path, monkeypatch):
    configure(monkeypatch)
    with TestClient(make_app(tmp_path), raise_server_exceptions=False) as client:
        unavailable = client.get("/api/tool-approvals", headers=headers("operator"))
        assert unavailable.status_code == 503
        assert "no-store" in unavailable.headers["cache-control"]
        assert client.get("/api/tool-approvals", headers=headers("user")).status_code == 403


@pytest.mark.parametrize("role", ["admin", "operator", "user", None])
def test_role_matrix(private_client, role):
    client = private_client
    identity = headers(role)
    admin = role == "admin"
    operator = admin or role == "operator"
    for url, allowed in (
        ("/messenger", True), ("/api/sessions", True), ("/console", operator),
        ("/admin", admin), ("/api/model-profiles", admin), ("/api/tool-approvals", operator),
        ("/api/channels/config", admin), ("/api/admin/local-models", admin),
    ):
        response = client.get(url, headers=identity)
        assert response.status_code == (401 if not role else 200 if allowed else 403), url
    access = client.get("/api/access", headers=identity)
    if role:
        assert access.json()["role"] == role
        assert access.json()["can_access_console"] == operator
        assert access.json()["can_use_agent"] == operator
        assert access.json()["can_manage_admin"] == admin
    else:
        assert access.status_code == 401


def test_private_snapshots_and_attachments_follow_owner(private_client):
    client = private_client
    admin, second = headers("admin"), headers("second")
    path = "/api/character-profiles"
    # The built-in role exists in both accounts. Only its private snapshot differs.
    versions = path + "/default/versions"
    assert client.post(versions, headers=admin, json={}).status_code == 200
    saved, = client.get(versions, headers=admin).json()["versions"]
    assert client.get(versions, headers=second).json()["versions"] == []
    assert client.get(versions + "/" + saved["id"], headers=second).status_code == 404
    assert client.get(versions, headers=headers("user")).status_code == 403
    file = client.post("/api/attachments/files", headers=admin,
                       files={"file": ("note.txt", b"synthetic attachment", "text/plain")})
    assert file.status_code == 200
    url = "/api/attachments/" + file.json()["attachment_id"] + "/content"
    assert client.get(url, headers=admin).content == b"synthetic attachment"
    assert client.get(url, headers=second).status_code == 404
    assert client.get(url, headers=headers("user")).status_code == 404
    assert client.get(url).status_code == 401
    assert "no-store" in client.get(url, headers=admin).headers["cache-control"]


def test_protected_responses_are_not_stored_even_on_errors(private_client):
    for path, role, expected in (
        ("/api/sessions", "user", 200), ("/api/web/config", "operator", 200),
        ("/api/access", "admin", 200), ("/api/sessions/absent", "user", 404),
        ("/admin", "user", 403), ("/api/access", None, 401), ("/messenger", "admin", 200),
    ):
        response = private_client.get(path, headers=headers(role))
        assert response.status_code == expected
        assert "no-store" in response.headers.get("cache-control", ""), path


def test_a_stale_tab_does_not_create_a_session_for_the_next_user(private_client):
    first, second = headers("admin"), headers("second")
    document = private_client.get("/messenger", headers=first)
    assert "admin@example.test" not in document.text
    tag = re.search(r'<meta name="echobot-view" content="([^"]+)">', document.text)
    assert tag
    view = {"X-EchoBot-View": tag.group(1)}
    assert private_client.get("/api/access", headers={**first, **view}).status_code == 200
    response = private_client.post("/api/sessions", headers={**second, **view}, json={"name": "stale"})
    assert response.status_code == 409 and response.headers["X-EchoBot-View-Changed"] == "1"
    assert private_client.get("/api/sessions/stale", headers=second).status_code == 404
    signed_out = private_client.get("/api/access", headers=view)
    assert signed_out.status_code == 401 and signed_out.headers["X-EchoBot-View-Changed"] == "1"
    # Older clients need no new header. Same name, different owners, different histories.
    for actor in (first, second):
        assert private_client.post("/api/sessions", headers=actor, json={"name": "shared"}).is_success
    assert private_client.post("/api/chat", headers=first,
                               json={"session_name": "shared", "prompt": "private turn"}).is_success
    assert private_client.get("/api/sessions/shared", headers=second).json()["history"] == []


def test_role_trial_keeps_the_real_session_untouched(private_client, monkeypatch):
    from echobot.app.routers import character_trial
    from test_character_trial import FakeProvider

    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_URL", "http://192.168.1.7/v1")
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_ALLOWED", "local-a")
    monkeypatch.setattr(character_trial.CharacterTrialService, "provider_factory",
                        staticmethod(lambda settings: FakeProvider(settings.model)))
    client = private_client
    admin = headers("admin")
    assert client.post("/api/sessions", headers=admin, json={"name": "preserved"}).is_success
    paths = ("/api/sessions", "/api/sessions/preserved", "/api/tool-approvals")
    before = [client.get(path, headers=admin).json() for path in paths]
    payload = {"prompt": "Private trial", "message": "Test message", "model": "local-a"}
    for role, status in (("admin", 200), ("operator", 403), ("user", 403), (None, 401)):
        result = client.post("/api/admin/character-trial", headers=headers(role), json=payload)
        assert result.status_code == status
        assert "no-store" in result.headers["cache-control"]
    assert [client.get(path, headers=admin).json() for path in paths] == before
