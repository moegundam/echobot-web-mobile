"""Release contracts for real access rules, private projections and reversible reads."""
import json

from fastapi.testclient import TestClient
import pytest

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.app.web_pages import WEB_PAGE_ROUTES
from echobot.models import LLMMessage
from echobot.runtime.sqlite_sessions import SQLiteSessionStore
from test_session_efficiency import make_app, session_client


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "admin@example.test,second@example.test")
    monkeypatch.setenv("ECHOBOT_OPERATOR_ALLOWLIST", "operator@example.test")
    with TestClient(make_app(tmp_path), follow_redirects=False) as client:
        yield client


def _headers(name):
    return {DEFAULT_TRUSTED_USER_HEADER: f"{name}@example.test"} if name else {}


def test_setup_parameter_does_not_bypass_page_or_api_permissions(managed, request):
    public = {"/messenger", "/stage", "/guide"}
    console = {"/web", "/console"}
    pages = {route.path for route in WEB_PAGE_ROUTES}
    assert len(pages) == 16 and public | console <= pages
    admin_apis = ("/api/admin/overview", "/api/admin/search?q=check", "/api/admin/sessions",
                  "/api/character-profiles", "/api/character-profiles/default/versions")
    for role in ("admin", "operator", "user", ""):
        headers = _headers(role)
        denied = 403 if role else 401
        access = managed.get("/api/access", headers=headers)
        assert access.status_code == (200 if role else 401)
        if role:
            payload = access.json()
            assert payload["role"] == role
            assert payload["can_manage_admin"] is (role == "admin")
            assert payload["can_access_console"] is (role != "user")
            assert payload["can_use_agent"] is (role != "user")
        allowed = {"admin": pages, "operator": public | console, "user": public, "": set()}[role]
        for path in sorted(pages):
            page = managed.get(path, params={"setup": 1}, headers=headers)
            assert page.status_code == (200 if path in allowed else denied), (role, path)
            if page.is_success:
                assert "private" in page.headers["cache-control"]
                assert "text/html" in page.headers["content-type"]
        for path in admin_apis:
            response = managed.get(path, headers=headers)
            assert response.status_code == (200 if role == "admin" else denied), (role, path)
        assert managed.get("/api/sessions", headers=headers).status_code == (200 if role else 401)
        request.node.user_properties.append((f"{role or 'anonymous'}_pages", len(allowed)))


def test_character_version_survives_setup_and_is_private_to_its_owner(managed):
    path = "/api/character-profiles/default/versions"
    owner = _headers("admin")
    saved = managed.post(path, headers=owner, json={})
    assert saved.status_code == 200
    version = path + "/" + saved.json()["id"]
    before = managed.get(version, headers=owner)
    assert before.is_success and before.json()["character"]["name"] == "default"
    assert "no-store" in before.headers["cache-control"]
    assert managed.get("/admin/characters?setup=1", headers=owner).is_success
    assert managed.get("/api/admin/overview", headers=owner).is_success
    for name in ("user", "operator"):
        assert managed.get(version, headers=_headers(name)).status_code == 403
        assert managed.post(path, headers=_headers(name), json={}).status_code == 403
    assert managed.get(version, headers=_headers("second")).status_code == 404
    assert managed.get(path, headers=_headers("second")).json()["versions"] == []
    assert managed.get(version, headers=owner).json() == before.json()
    assert managed.get(path, headers=owner).json()["versions"] == [saved.json()]


def _snapshot(store):
    if isinstance(store, SQLiteSessionStore):
        return (store.connection.execute("PRAGMA user_version").fetchone()[0],
                tuple(store.connection.iterdump()))
    return {file.name: file.read_bytes() for file in store.base_dir.glob("*.jsonl")}


@pytest.mark.parametrize("backend", ["jsonl", "sqlite"])
@pytest.mark.parametrize("optimized", [True, False])
def test_guided_reads_and_legacy_reads_preserve_stored_state(tmp_path, monkeypatch, backend, optimized):
    if not optimized:
        for flag in ("ECHOBOT_SESSION_INDEX", "ECHOBOT_SESSION_SYNC", "ECHOBOT_WEB_BUNDLE"):
            monkeypatch.setenv(flag, "0")
    with session_client(tmp_path, backend) as (client, store):
        assert client.get("/api/sessions/current").is_success
        assert client.get("/api/admin/overview").json()["setup"]["session"] is None
        session = store.create_session("preserved")
        session.metadata = {"role_name": "default", "route_mode": "chat_only",
                            "extension": {"untouched": [1, "保留"]}}
        session.compressed_summary = "fixture-summary"
        session.history = [LLMMessage(role="user", content=f"fixture-private-{n}") for n in range(125)]
        store.save_session(session)
        store.set_current_session("preserved")
        pointer = store.get_current_session_pointer()
        before = _snapshot(store)
        assert before
        original = client.get("/api/sessions/preserved")
        assert len(original.json()["history"]) == 125
        full = client.get("/api/sessions").json()
        page = client.get("/api/admin/sessions?q=PRESERVED").json()
        assert page["items"] == [row for row in full if row["name"] == "preserved"]
        overview = client.get("/api/admin/overview").json()
        assert overview["setup"]["step"] == "resume"
        assert overview["setup"]["session"]["name"] == "preserved"
        projection = json.dumps([overview, page])
        for private in ("fixture-summary", "fixture-private", "untouched"):
            assert private not in projection
        assert client.get("/api/sessions/preserved").json() == original.json()
        assert ("x-session-revision" in original.headers) is optimized
        if not optimized:
            assert client.get("/api/sessions/preserved/sync").status_code == 404
            assert "/web/assets/dist/" not in client.get("/console").text
        assert store.get_current_session_pointer() == pointer
        assert _snapshot(store) == before
