"""Read-only paging must share the existing owner and pending-deletion boundaries."""

from unittest.mock import patch

from fastapi.testclient import TestClient

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.models import LLMMessage
from test_session_efficiency import make_app


URL = "/api/admin/sessions"


def test_admin_session_page_matches_existing_safe_summary_and_bounds(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        store = client.app.state.runtime.context.session_store
        for index in range(103):
            session = store.create_session(f"trial-{index:03d}")
            if index == 102:
                session.metadata.update(role_name="試讀夥伴", route_mode="chat_only", internal="not public")
                session.history.append(LLMMessage(role="user", content="private message"))
                store.save_session(session)
        full = client.get("/api/sessions").json()
        response = client.get(URL)
        assert response.status_code == 200
        assert "private" in response.headers["cache-control"] and "no-store" in response.headers["cache-control"]
        assert "private message" not in response.text and "not public" not in response.text
        data = response.json()
        assert data == {"items": full[:50], "total": 103, "page": 1, "page_size": 50, "pages": 3}
        last = client.get(URL, params={"q": "TRIAL", "page": 105, "page_size": 100}).json()
        assert last == {"items": full[100:], "total": 103, "page": 2, "page_size": 100, "pages": 2}
        hits = client.get(URL, params={"q": " 夥伴 ", "mode": "chat_only"}).json()
        assert hits["items"] == [next(item for item in full if item["name"] == "trial-102")]
        empty = client.get(URL, params={"q": "夥伴", "mode": "force_agent", "page": 2}).json()
        assert empty == {"items": [], "total": 0, "page": 1, "page_size": 50, "pages": 1}
        for params in ({"page_size": 0}, {"page_size": 101}, {"page": 0}, {"mode": "invalid"}, {"q": "x" * 101}):
            assert client.get(URL, params=params).status_code == 422
        assert client.get("/api/sessions").json() == full


def test_pending_deletions_are_filtered_before_count_and_offset(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        runtime = client.app.state.runtime
        for name in ["one", "two", "hidden"]:
            runtime.context.session_store.create_session(name)
        journal = runtime.session_service._deletion_journal
        with patch.object(journal, "pending_names", return_value=["hidden"]):
            pages = [client.get(URL, params={"page": n, "page_size": 1}).json() for n in (1, 2)]
        assert all(page["total"] == page["pages"] == 2 for page in pages)
        assert [page["items"][0]["name"] for page in pages] == ["two", "one"]


def test_admin_search_never_crosses_users_or_grants_operator_access(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "alpha@example.test,beta@example.test")
    monkeypatch.setenv("ECHOBOT_OPERATOR_ALLOWLIST", "operator@example.test")

    def auth(name):
        return {DEFAULT_TRUSTED_USER_HEADER: name + "@example.test"}

    with TestClient(make_app(tmp_path)) as client:
        assert client.post("/api/sessions", headers=auth("alpha"), json={"name": "private-a"}).is_success
        for owner, expected in (("alpha", 1), ("beta", 0)):
            result = client.get(URL, headers=auth(owner), params={"q": "private-a"})
            assert result.status_code == 200
            assert result.json()["total"] == expected
        for actor in ("operator", "user"):
            assert client.get(URL, headers=auth(actor)).status_code == 403
        assert client.get(URL).status_code in (401, 403)
