"""Real session endpoints, synthetic data, no live provider."""
from fastapi.testclient import TestClient
from test_session_efficiency import make_app

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.models import LLMMessage


def test_bounded_history_pages_resume_and_sync(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        store = client.app.state.runtime.context.session_store
        chat = store.create_session("long")
        chat.history = [LLMMessage(role="user", content=f"{i:06}" + "測" * 114) for i in range(10000)]
        chat.history.insert(-3, LLMMessage(role="system", content="not shown"))
        chat.compressed_summary = "do not expose the system summary"
        store.save_session(chat)
        url = "/api/sessions/long/history"
        response = client.get(url)
        assert response.status_code == 200
        assert len(response.content) < 100000 and "no-store" in response.headers["cache-control"]
        assert "not shown" not in response.text and chat.compressed_summary not in response.text
        data = response.json()
        assert data["message_count"] == 10001 and data["has_more"]
        assert len(data["history"]) == 60
        assert int(data["history"][0]["content"][:6]) == 9940
        older = client.get(url, params={"before": data["before"], "limit": 23}).json()
        assert len(older["history"]) == 23 and int(older["history"][-1]["content"][:6]) == 9939
        assert older["revision"] == data["revision"]
        sync = "/api/sessions/long/sync"
        params = {"since_revision": data["revision"], "message_count": 10001}
        assert client.get(sync, params=params, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        chat.history.append(LLMMessage(role="assistant", content="new"))
        store.save_session(chat)
        update = client.get(sync, params=params).json()
        assert update["mode"] == "append" and len(update["history"]) == 1
        chat.history[0].content = "rewritten"
        store.save_session(chat)
        assert client.get(url, params={"before": data["before"]}).status_code == 409
        assert client.get(url, params={"limit": 0}).status_code == 422
        assert client.get(url, params={"limit": 101}).status_code == 422
        assert client.get(url, params={"before": "unknown"}).status_code == 409


def test_window_ownership_and_deletion_barriers(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "alpha@example.test")
    alpha = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
    beta = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}
    url = "/api/sessions/example/history"
    with TestClient(make_app(tmp_path)) as client:
        for headers in (alpha, beta):
            assert client.post("/api/sessions", json={"name":"example"}, headers=headers).status_code == 200
        assert client.get(url).status_code in (401, 403)
        assert client.get(url, headers=alpha).json()["history"] == []
        client.post("/api/chat/stream", headers=alpha, json={"session_name":"example","prompt":"ping"})
        latest = client.get(url, headers=alpha, params={"limit":1}).json()
        assert latest["before"]
        params = {"before": latest["before"]}
        assert client.get(url, headers=beta, params=params).status_code == 409
        page = client.get(url, headers=alpha, params=params).json()
        assert not page["before"] and not page["has_more"]
        assert page["history"][0]["content"] == "ping"
        assert client.delete("/api/sessions/example", headers=alpha).status_code == 200
        assert client.post("/api/sessions", json={"name":"example"}, headers=alpha).status_code == 200
        assert client.get(url, headers=alpha, params=params).status_code == 409
        monkeypatch.setenv("ECHOBOT_SESSION_SYNC", "0")
        assert client.get(url, headers=alpha).status_code == 404
        assert client.get("/api/sessions/example", headers=alpha).status_code == 200


def test_stable_paging_reads_only_ranges_across_hidden_records(tmp_path):
    import asyncio
    from unittest.mock import patch
    from echobot.app.services.session_sync import SessionSync
    from echobot.runtime.sessions import SessionStore
    from echobot.runtime.sqlite_sessions import SQLiteSessionStore
    from echobot.runtime.session_service import SessionLifecycleService

    async def check(store):
        session = store.create_session("ranges")
        session.history = [LLMMessage(role="user", content=str(i)) for i in range(1024)]
        for _ in range(261):
            session.history.insert(-4, LLMMessage(role="system", content="private"))
        store.save_session(session)
        service = SessionLifecycleService(store)
        sync = SessionSync()
        latest = await sync.page(service, "ranges", "", 3)
        assert [m.content for m in latest.history] == ["1021", "1022", "1023"]
        with patch.object(store, "load_session", side_effect=AssertionError("unbounded reread")):
            middle = await sync.page(service, "ranges", latest.before, 5)
            assert [m.content for m in middle.history] == ["1016", "1017", "1018", "1019", "1020"]
            early = await sync.page(service, "ranges", middle.before, 100)
            assert len(early.history) == 100 and early.history[-1].content == "1015"

    asyncio.run(check(SessionStore(tmp_path / "ranges")))
    with SQLiteSessionStore(tmp_path / "ranges.db") as sqlite:
        asyncio.run(check(sqlite))


def test_paged_reread_refuses_a_rewrite_between_index_and_delivery(tmp_path):
    import asyncio
    from unittest.mock import patch
    import pytest
    from echobot.app.services.session_sync import SessionSync, StalePage
    from echobot.runtime.sessions import SessionStore
    from echobot.runtime.session_service import SessionLifecycleService

    async def scenario():
        store = SessionStore(tmp_path)
        chat = store.create_session("race")
        chat.history = [LLMMessage(role="user", content=str(i)) for i in range(150)]
        store.save_session(chat)
        service = SessionLifecycleService(store)
        sync = SessionSync()
        latest = await sync.page(service, chat.name, "", 30)
        original = store.history_slice

        def replace_during_read(name, start, end):
            window = original(name, start, end)
            chat.history[0].content = "changed by another writer"
            SessionStore(tmp_path).save_session(chat)
            return window

        with patch.object(store, "history_slice", side_effect=replace_during_read):
            with pytest.raises(StalePage):
                await sync.page(service, chat.name, latest.before, 30)

    asyncio.run(scenario())
