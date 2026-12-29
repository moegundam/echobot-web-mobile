"""A reusable page order must observe changes both inside and outside this process."""
from unittest.mock import patch

from echobot.runtime.sessions import SessionStore


def page(store, query="", excluded=None):
    rows, count, _ = store.session_page(query=query, mode="", page=1, page_size=4, excluded=excluded or set())
    assert len(rows) == count
    return [row.name for row in rows]


def test_reuse_sort_until_next_write_rename_or_delete(tmp_path):
    store, other = SessionStore(tmp_path), SessionStore(tmp_path)
    with patch("echobot.runtime.sessions._now_text", return_value="2026-01-01"):
        store.create_session("alpha")
    with patch("echobot.runtime.sessions._now_text", return_value="2026-01-02"):
        store.create_session("beta")
    assert page(store) == ["beta", "alpha"]
    with patch.object(store, "_sort_page_rows", wraps=store._sort_page_rows) as sort:
        assert page(store, query="BE") == ["beta"]
        assert page(store, excluded={"beta"}) == ["alpha"]
        assert page(store) == ["beta", "alpha"]
        assert not sort.called
        other.rename_session("beta", "gamma")
        assert set(page(store)) == {"alpha", "gamma"}
        assert sort.call_count == 1
        other.delete_session("gamma")
        assert page(store) == ["alpha"]
        store.delete_session("alpha")
        assert page(store) == []
        other.create_session("delta")
        assert page(store) == ["delta"]


def test_index_disabled_does_not_keep_page_records(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_SESSION_INDEX", "0")
    store = SessionStore(tmp_path)
    store.create_session("first")
    assert page(store) == ["first"]
    assert store._page_rows is None


def test_external_change_seen_via_legacy_reader_and_page_results_are_detached(tmp_path):
    store, other = SessionStore(tmp_path), SessionStore(tmp_path)
    with patch("echobot.runtime.sessions._now_text", return_value="2026-01-01"):
        store.create_session("bravo")
        store.create_session("alpha")
    assert page(store) == ["alpha", "bravo"]
    rows, *_ = store.session_page(query="", mode="", page=1, page_size=1, excluded=set())
    rows[0].name = "changed"
    rows[0].metadata["role_name"] = "changed"
    assert page(store) == ["alpha", "bravo"]
    with patch("echobot.runtime.sessions._now_text", return_value="2026-01-02"):
        other.save_session(other.load_session("bravo"))
    assert [s.name for s in store.list_sessions()] == ["bravo", "alpha"]
    assert page(store) == ["bravo", "alpha"]
    other.delete_session("bravo")
    other.create_session("charlie")
    assert set(page(store)) == {"charlie", "alpha"}
