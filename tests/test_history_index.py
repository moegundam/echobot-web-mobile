"""Exercise the real stores and the same history service used by Messenger."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest

from echobot.app.services.session_sync import SessionSync, StalePage
from echobot.models import LLMMessage
from echobot.runtime.session_service import SessionLifecycleService
from echobot.runtime.sessions import SessionStore
from echobot.runtime.sqlite_sessions import SQLiteSessionStore


@pytest.fixture(params=["jsonl", "sqlite"])
def stores(tmp_path, request):
    if request.param == "jsonl":
        yield SessionStore(tmp_path), SessionStore(tmp_path)
    else:
        path = tmp_path / "sessions.db"
        with SQLiteSessionStore(path) as reader, SQLiteSessionStore(path) as writer:
            yield reader, writer


def _seed(writer):
    session = writer.create_session("history")
    session.history = [LLMMessage(role="user", content=str(i)) for i in range(1024)]
    session.history.extend(LLMMessage(role="tool", content="private") for _ in range(133))
    session.compressed_summary = "never sent with a page or delta"
    writer.save_session(session)
    return session


def test_first_page_and_verified_delta_do_not_load_every_message(stores):
    reader, writer = stores
    session = _seed(writer)
    service = SessionLifecycleService(reader)
    sync = SessionSync()

    async def run():
        with patch.object(reader, "load_session", side_effect=AssertionError("full load")):
            page = await sync.page(service, session.name, "", 60)
            assert page.message_count == 1157
            assert [m.content for m in page.history] == [str(i) for i in range(964, 1024)]
            lookup = (service, session.name, page.revision, page.message_count)
            assert (await sync.read(*lookup)).mode == "unchanged"
            session.history.append(LLMMessage(role="assistant", content="new"))
            writer.save_session(session)
            delta = await sync.read(*lookup)
            assert delta.mode == "append" and delta.message_count == 1158
            assert [m.content for m in delta.history] == ["new"]
            assert not delta.compressed_summary
            older = await sync.page(service, session.name, page.before, 2)
            assert [m.content for m in older.history] == ["962", "963"]

    asyncio.run(run())


@pytest.mark.parametrize("edit", ["history", "summary", "shrink"])
def test_first_page_proof_rejects_changes_outside_the_window(stores, edit):
    reader, writer = stores
    session = _seed(writer)
    service = SessionLifecycleService(reader)
    sync = SessionSync()

    async def run():
        page = await sync.page(service, session.name, "", 4)
        if edit == "history":
            session.history[0].content = "rewritten"
        elif edit == "summary":
            session.compressed_summary = "new summary"
        else:
            del session.history[:20]
        session.history.append(LLMMessage(role="user", content="added"))
        writer.save_session(session)
        with pytest.raises(StalePage):
            await sync.page(service, session.name, page.before, 4)
        result = await sync.read(service, session.name, page.revision, page.message_count)
        assert result.mode == "replace" and len(result.history) == len(session.history)
        assert result.compressed_summary == session.compressed_summary

    asyncio.run(run())


def test_first_page_refuses_a_concurrent_rewrite(stores):
    reader, writer = stores
    session = _seed(writer)
    service = SessionLifecycleService(reader)
    original = reader.history_slice

    def rewrite(*args):
        rows = original(*args)
        session.history[0].content = "changed"
        writer.save_session(session)
        return rows

    with patch.object(reader, "history_slice", side_effect=rewrite):
        with pytest.raises(StalePage):
            asyncio.run(SessionSync().page(service, session.name, "", 2))


def test_legacy_layout_and_index_rollback_keep_original_data(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    session = _seed(store)
    path = tmp_path / "history.jsonl"
    original = path.read_bytes().replace(b"\n", b"\r")
    path.write_bytes(original)
    for enabled in ["1", "0"]:
        monkeypatch.setenv("ECHOBOT_SESSION_INDEX", enabled)
        reader = SessionStore(tmp_path)
        service = SessionLifecycleService(reader)
        page = asyncio.run(SessionSync().page(service, session.name, "", 2))
        assert [m.content for m in page.history] == ["1022", "1023"]
        assert path.read_bytes() == original


def test_empty_session_reopens_without_a_rescan_and_then_appends(stores):
    reader, writer = stores
    session = writer.create_session("history")
    sync = SessionSync()
    service = SessionLifecycleService(reader)

    async def run():
        first = await sync.page(service, session.name, "", 60)
        assert first.history == [] and not first.has_more and first.message_count == 0
        with patch.object(reader, "history_index", side_effect=AssertionError("rescanned")):
            reopened = await sync.page(service, session.name, "", 60)
        assert reopened.revision != first.revision
        session.history.append(LLMMessage(role="user", content="first"))
        writer.save_session(session)
        delta = await sync.read(service, session.name, reopened.revision, 0)
        assert delta.mode == "append" and delta.message_count == 1
        assert delta.history[0].content == "first"

    asyncio.run(run())


def test_indexed_delta_race_forces_a_fresh_replacement(stores):
    reader, writer = stores
    session = _seed(writer)
    service = SessionLifecycleService(reader)
    sync = SessionSync()
    original = reader.history_slice

    def rewrite(*args):
        rows = original(*args)
        session.history[-1].content = "actual replacement"
        writer.save_session(session)
        return rows

    async def run():
        first = await sync.page(service, session.name, "", 2)
        session.history.append(LLMMessage(role="assistant", content="out of date"))
        writer.save_session(session)
        with patch.object(reader, "history_slice", side_effect=rewrite):
            result = await sync.read(service, session.name, first.revision, first.message_count)
        assert result.mode == "replace"
        assert result.history[-1].content == "actual replacement"

    asyncio.run(run())


def test_sqlite_legacy_gap_and_readonly_source_are_preserved(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with SQLiteSessionStore(path) as writer:
        _seed(writer)
        with writer.transaction() as connection:
            connection.execute("DELETE FROM messages WHERE session_name = 'history' AND position = 1")
    with SQLiteSessionStore.open_readonly(path) as reader:
        service = SessionLifecycleService(reader)
        sync = SessionSync()
        first = asyncio.run(sync.page(service, "history", "", 60))
        assert first.message_count == 1156
        assert [m.content for m in first.history] == [str(i) for i in range(964, 1024)]
        older = asyncio.run(sync.page(service, "history", first.before, 2))
        assert [m.content for m in older.history] == ["962", "963"]
        assert reader.connection.total_changes == 0
