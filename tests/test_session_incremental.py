"""Performance and recovery contracts for append-heavy session persistence."""
from __future__ import annotations

from pathlib import Path
import shutil
from unittest.mock import patch

from echobot.models import LLMMessage
from echobot.runtime.sessions import SessionStore
from echobot.runtime.sqlite_sessions import SQLiteSessionStore


def _messages(count: int, *, start: int = 0) -> list[LLMMessage]:
    return [
        LLMMessage(role="user" if index % 2 == 0 else "assistant", content=f"message-{index}")
        for index in range(start, start + count)
    ]


def test_sqlite_appending_two_messages_does_not_rewrite_ten_thousand(tmp_path: Path):
    store = SQLiteSessionStore(tmp_path / "sessions.sqlite3")
    session = store.create_session("long")
    session.history = _messages(10_000)
    store.save_session(session)

    statements: list[str] = []
    store.connection.set_trace_callback(statements.append)
    session.history.extend(_messages(2, start=10_000))
    store.save_session(session)

    normalized = [statement.upper() for statement in statements]
    inserts = [statement for statement in normalized if "INSERT INTO MESSAGES" in statement]
    assert len(inserts) == 2
    assert not any("DELETE FROM MESSAGES" in statement for statement in normalized)
    assert not any("INSERT OR REPLACE INTO SESSIONS" in statement for statement in normalized)
    assert [message.content for message in store.load_session("long").history[-2:]] == [
        "message-10000", "message-10001",
    ]


def test_sqlite_rewrites_safely_when_history_is_edited_or_shortened(tmp_path: Path):
    store = SQLiteSessionStore(tmp_path / "sessions.sqlite3")
    session = store.create_session("edited")
    session.history = _messages(4)
    store.save_session(session)

    session.history[1] = LLMMessage(role="assistant", content="corrected")
    session.history.pop()
    store.save_session(session)

    loaded = store.load_session("edited")
    assert [message.content for message in loaded.history] == ["message-0", "corrected", "message-2"]


def test_sqlite_append_does_not_drop_a_separate_writer_update(tmp_path: Path):
    path = tmp_path / "sessions.sqlite3"
    first = SQLiteSessionStore(path)
    second = SQLiteSessionStore(path)
    session = first.create_session("shared")
    session.history = _messages(2)
    first.save_session(session)

    updated = second.load_session("shared")
    updated.history.extend(_messages(2, start=2))
    second.save_session(updated)

    assert [message.content for message in first.load_session("shared").history] == [
        "message-0", "message-1", "message-2", "message-3",
    ]


def test_jsonl_remains_atomic_for_history_edits_and_appends(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    session = store.create_session("journal")
    session.history = _messages(3)
    store.save_session(session)
    session.history.extend(_messages(2, start=3))
    store.save_session(session)

    path = tmp_path / "sessions" / "journal.jsonl"
    loaded = store.load_session("journal")
    assert [message.content for message in loaded.history] == [f"message-{index}" for index in range(5)]
    assert path.read_text(encoding="utf-8").count('"type": "session"') == 1


def test_large_jsonl_append_uses_verified_copy_on_write_clone(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    session = store.create_session("large")
    session.history = _messages(5_000)
    store.save_session(session)
    path = tmp_path / "sessions" / "large.jsonl"
    original = path.read_bytes()
    session.history.extend(_messages(2, start=5_000))

    def clone(source: Path, destination: Path) -> bool:
        shutil.copyfile(source, destination)
        assert source.read_bytes() == original
        return True

    with patch("echobot.runtime.jsonl_append.clone_file", side_effect=clone) as copied, patch(
        "echobot.runtime.sessions.atomic_write_text",
    ) as rewritten:
        store.save_session(session)

    copied.assert_called_once()
    rewritten.assert_not_called()
    assert [message.content for message in store.load_session("large").history[-2:]] == [
        "message-5000", "message-5001",
    ]


def test_jsonl_clone_failure_or_changed_header_falls_back_without_touching_source(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    session = store.create_session("fallback")
    session.history = _messages(5_000)
    store.save_session(session)
    path = tmp_path / "sessions" / "fallback.jsonl"
    original = path.read_bytes()
    session.history.extend(_messages(2, start=5_000))

    with patch("echobot.runtime.jsonl_append.clone_file", return_value=False), patch(
        "echobot.runtime.sessions.atomic_write_text",
        wraps=__import__("echobot.runtime.sessions", fromlist=["atomic_write_text"]).atomic_write_text,
    ) as rewritten:
        store.save_session(session)
    rewritten.assert_called_once()
    assert path.read_bytes() != original

    changed = store.load_session("fallback")
    changed.metadata = {"new": "metadata changes the header length"}
    changed.history.extend(_messages(1, start=5_002))
    with patch("echobot.runtime.jsonl_append.clone_file") as copied:
        store.save_session(changed)
    copied.assert_not_called()
    assert store.load_session("fallback").metadata == changed.metadata
