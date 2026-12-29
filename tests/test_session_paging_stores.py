from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from echobot.runtime.sessions import ChatSession, SessionStore
from echobot.runtime.sqlite_sessions import SQLiteSessionStore


def _stores(root: Path):
    jsonl = SessionStore(root / "jsonl")
    sqlite = SQLiteSessionStore(root / "sqlite" / "sessions.sqlite3")
    try:
        yield jsonl
        yield sqlite
    finally:
        sqlite.close()


def _save(store, name: str, updated_at: str, metadata: dict[str, object]) -> None:
    module = "echobot.runtime.sqlite_sessions" if isinstance(store, SQLiteSessionStore) else "echobot.runtime.sessions"
    with patch(f"{module}._now_text", return_value=updated_at):
        store.save_session(ChatSession(name=name, history=[], updated_at=updated_at, metadata=metadata))


def test_session_page_filters_normalized_metadata_and_excludes_before_count(tmp_path):
    for store in _stores(tmp_path):
        _save(store, "alpha", "2026-01-03T00:00:00+00:00", {"role_name": "研究", "route_mode": "chat_only"})
        _save(store, "中文", "2026-01-02T00:00:00+00:00", {"channel_type": "Telegram", "channel_integration_id": "台北"})
        _save(store, "hidden", "2026-01-01T00:00:00+00:00", {"role_name": "research", "route_mode": "force_agent"})

        items, total, page = store.session_page(
            query="研究",
            mode="chat_only",
            page=9,
            page_size=1,
            excluded={"hidden"},
        )
        assert [item.name for item in items] == ["alpha"]
        assert (total, page) == (1, 1)

        items, total, page = store.session_page(
            query="台北",
            mode="",
            page=1,
            page_size=10,
            excluded=set(),
        )
        assert [item.name for item in items] == ["中文"]
        assert (total, page) == (1, 1)


def test_session_page_orders_ties_clamps_and_does_not_return_cache_references(tmp_path):
    for store in _stores(tmp_path):
        for name in ("zeta", "alpha", "beta"):
            _save(store, name, "2026-01-01T00:00:00+00:00", {"role_name": "Operator"})

        items, total, page = store.session_page(
            query="",
            mode="auto",
            page=0,
            page_size=2,
            excluded=set(),
        )
        assert [item.name for item in items] == ["alpha", "beta"]
        assert (total, page) == (3, 1)
        items[0].metadata["role_name"] = "mutated"
        again, _, last_page = store.session_page(
            query="OPERATOR",
            mode="",
            page=99,
            page_size=2,
            excluded=set(),
        )
        assert [item.name for item in again] == ["zeta"]
        assert last_page == 2
        assert again[0].metadata["role_name"] == "Operator"


def test_session_page_invalidates_jsonl_summaries_after_another_writer_updates(tmp_path):
    first = SessionStore(tmp_path / "sessions")
    second = SessionStore(tmp_path / "sessions")
    _save(first, "one", "2026-01-01T00:00:00+00:00", {"role_name": "old"})
    first.session_page(query="", mode="", page=1, page_size=10, excluded=set())
    with patch.object(first, "_read_jsonl_summary", wraps=first._read_jsonl_summary) as read:
        first.session_page(query="", mode="", page=1, page_size=10, excluded=set())
        assert not read.called
        changed = second.load_session("one")
        changed.metadata["role_name"] = "new"
        second.save_session(changed)
        items, total, _ = first.session_page(
            query="NEW", mode="", page=1, page_size=10, excluded=set(),
        )
    assert [item.name for item in items] == ["one"]
    assert total == 1
    assert read.call_count == 1
