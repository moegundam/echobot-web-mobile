"""Offline regression checks, with a fresh workspace and no provider calls."""
from contextlib import ExitStack, contextmanager
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from test_app_api import build_test_context, build_test_tts_service

from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.models import LLMMessage
from echobot.runtime.bootstrap import RuntimeOptions
from echobot.runtime.sessions import SessionStore
from echobot.runtime.sqlite_sessions import SQLiteSessionStore


def make_app(workspace):
    return create_app(
        runtime_options=RuntimeOptions(
            workspace=workspace, no_tools=True, no_skills=True,
            no_memory=True, no_heartbeat=True,
        ),
        channel_config_path=workspace / ".echobot" / "channels.json",
        context_builder=build_test_context,
        tts_service_builder=build_test_tts_service,
    )


@contextmanager
def session_client(workspace, backend):
    """Use the actual application and close its test storage even on assertion failure."""
    with ExitStack() as stack:
        if backend == "sqlite":
            def sqlite_store(path):
                return stack.enter_context(SQLiteSessionStore(path / "candidate.db"))

            stack.enter_context(patch("app_api_fixtures.SessionStore", side_effect=sqlite_store))
        client = stack.enter_context(TestClient(make_app(workspace)))
        store = client.app.state.runtime.context.session_store
        assert isinstance(store, SQLiteSessionStore) == (backend == "sqlite")
        yield client, store


def test_jsonl_summary_index_avoids_reparsing_and_tracks_other_writers(tmp_path):
    store = SessionStore(tmp_path)
    other = SessionStore(tmp_path)
    for name in ("one", "two"):
        store.create_session(name)
    store.list_sessions()
    with patch.object(store, "_scan_jsonl", wraps=store._scan_jsonl) as read:
        summaries = store.list_sessions()
        summaries[0].metadata["unexpected"] = True
        assert all("unexpected" not in item.metadata for item in store.list_sessions())
        assert not read.called
        session = other.load_session("one")
        session.history.append(LLMMessage(role="user", content="甲"))
        other.save_session(session)
        assert {i.name: i.message_count for i in store.list_sessions()} == {"one": 1, "two": 0}
        assert read.call_count == 1
        other.rename_session("one", "three")
        other.delete_session("two")
        assert [i.name for i in store.list_sessions()] == ["three"]
        other.delete_session("three")
        assert not store.list_sessions()


def test_unchanged_summary_scan_uses_directory_metadata_without_building_paths(tmp_path):
    store = SessionStore(tmp_path)
    for name in ("z-last", "a-first"):
        store.create_session(name)
    expected = store.list_sessions()
    with patch.object(store, "_file_stamp", wraps=store._file_stamp) as paths:
        assert store.list_sessions() == expected
        paths.assert_not_called()


@pytest.mark.parametrize("sqlite", [False, True])
def test_change_stamp_includes_external_rewrites_and_deletions(tmp_path, sqlite):
    def open_store():
        return SQLiteSessionStore(tmp_path / "sessions.db") if sqlite else SessionStore(tmp_path)
    store, other = open_store(), open_store()
    try:
        store.create_session("sample")
        stamp = store.session_stamp("sample")
        assert stamp is not None and store.session_stamp("sample") == stamp
        other.save_session(other.load_session("sample"))
        assert store.session_stamp("sample") != stamp
        stamp = store.session_stamp("sample")
        store.save_session(store.load_session("sample"))
        assert store.session_stamp("sample") != stamp
        other.delete_session("sample")
        assert store.session_stamp("sample") != stamp
    finally:
        if sqlite:
            store.close()
            other.close()


def test_session_delta_and_replacement_with_same_timestamp(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        store = client.app.state.runtime.context.session_store
        url = "/api/sessions/default/sync"
        initial = client.get("/api/sessions/current")
        assert "revision" not in initial.json()
        revision = initial.headers["x-session-revision"]
        params = {"since_revision": revision, "message_count": 0}
        same = client.get(url, params=params)
        assert same.json()["mode"] == "unchanged" and not same.json()["history"]
        assert "private" in same.headers["cache-control"]
        with patch.object(store, "load_session", side_effect=AssertionError("warm read")):
            cached = client.get(url, params=params, headers={"If-None-Match": same.headers["etag"]})
            assert cached.status_code == 304 and not cached.content
        session = store.load_session("default")
        with patch("echobot.runtime.sessions._now_text", return_value=session.updated_at):
            session.history.append(LLMMessage(role="assistant", content="A"))
            store.save_session(session)
            first = client.get(url, params=params).json()
            assert first["mode"] == "append"
            params = {"since_revision": first["revision"], "message_count": 1}
            session.history.append(LLMMessage(role="user", content="B"))
            store.save_session(session)
            second = client.get(url, params=params).json()
            assert second["mode"] == "append" and second["message_count"] == 2
            assert [msg["content"] for msg in second["history"]] == ["B"]
            session.history[0] = LLMMessage(role="assistant", content="C")
            store.save_session(session)
            reset = client.get(url, params=params).json()
            assert reset["mode"] == "replace" and reset["history"][0]["content"] == "C"
            assert reset["revision"] != second["revision"]
            session.compressed_summary = "短摘要"
            session.history.clear()
            store.save_session(session)
            assert client.get(url, params=params).json()["mode"] == "replace"
        store.delete_session("default")
        assert client.get(url, params=params).status_code == 404
        store.create_session("default")
        assert client.get(url, params=params).json()["mode"] == "replace"
        assert client.get(url, params={"message_count": -1}).status_code == 422


def test_sync_is_user_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "alpha@example.test")
    with TestClient(make_app(tmp_path)) as client:
        headers = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
        beta = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}
        client.post("/api/sessions", json={"name": "private-a"}, headers=headers)
        url = "/api/sessions/private-a/sync"
        first = client.get(url, headers=headers)
        assert first.status_code == 200
        assert client.get(url).status_code in (401, 403)
        assert client.get(url, headers={**beta, "If-None-Match": first.headers["etag"]}).status_code == 404
        client.post("/api/sessions", json={"name": "private-a"}, headers=beta)
        foreign = client.get(url, params={"since_revision": first.json()["revision"], "message_count": 0}, headers=beta)
        assert foreign.json()["mode"] == "replace"
        assert foreign.headers["etag"] != first.headers["etag"]


def test_configuration_minimal_response_is_opt_in(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/api/sessions/current").status_code == 200
        url = "/api/sessions/default/configuration"
        body = {"route_mode": "chat_only", "role_name": "default", "channel_type": "", "channel_integration_id": ""}
        assert "history" in client.put(url, json=body).json()
        saved = client.put(url, json=body, headers={"Prefer": "return=minimal"})
        assert saved.status_code == 204 and not saved.content
        assert "history" in client.get("/api/sessions/default").json()


def test_messenger_stream_and_sync_client():
    subprocess.run(
        ["node", "tests/session_efficiency.mjs"],
        cwd=Path(__file__).resolve().parents[1], check=True, timeout=15,
    )


def test_cursor_invalidation_and_pending_deletion_barrier(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        url = "/api/sessions/sample/sync"
        assert client.post("/api/sessions", json={"name": "sample"}).status_code == 200
        snapshot = client.get(url).json()
        params = {"since_revision": snapshot["revision"], "message_count": 0}
        assert client.delete("/api/sessions/sample").status_code == 200
        assert client.post("/api/sessions", json={"name": "sample"}).status_code == 200
        reset = client.get(url, params=params)
        assert reset.json()["mode"] == "replace"
        params["since_revision"] = reset.json()["revision"]
        journal = client.app.state.runtime.session_service._deletion_journal
        journal.begin("sample")
        assert client.get(url, params=params, headers={"If-None-Match": reset.headers["etag"]}).status_code == 409


def test_rollback_without_changing_existing_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_SESSION_INDEX", "0")
    monkeypatch.setenv("ECHOBOT_SESSION_SYNC", "0")
    with TestClient(make_app(tmp_path)) as client:
        response = client.get("/api/sessions/current")
        assert "x-session-revision" not in response.headers
        assert client.get("/api/sessions/default/sync").status_code == 404
        store = client.app.state.runtime.context.session_store
        files = {path: path.read_bytes() for path in store.base_dir.glob("*.jsonl")}
        with patch.object(store, "_scan_jsonl", wraps=store._scan_jsonl) as read:
            store.list_sessions()
            store.list_sessions()
            assert read.call_count >= 2
        assert client.get("/api/sessions/default").json() == response.json()
        assert files and all(path.read_bytes() == data for path, data in files.items())


def test_sqlite_summary_invalidates_across_connections(tmp_path):
    path = tmp_path / "sessions.db"
    with SQLiteSessionStore(path) as first, SQLiteSessionStore(path) as second:
        session = first.create_session("one")
        assert second.list_sessions()[0].message_count == 0
        session.history.append(LLMMessage(role="user", content="新訊息"))
        first.save_session(session)
        assert second.list_sessions()[0].message_count == 1
        second.rename_session("one", "two")
        assert first.list_sessions()[0].name == "two"
        second.delete_session("two")
        assert first.list_sessions() == []
