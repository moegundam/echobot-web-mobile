import json
import sqlite3
from pathlib import Path

from scripts.rehearse_recovery import rehearse


def make_storage(path: Path) -> None:
    path.mkdir(mode=0o700)
    database = sqlite3.connect(path / "sessions.sqlite")
    database.execute("create table sessions (name text)")
    database.execute("create table memory_entries (memory_id text)")
    database.execute("insert into sessions values ('synthetic')")
    database.execute("insert into memory_entries values ('memory-1')")
    database.commit()
    database.close()
    (path / "events.jsonl").write_text('{"kind":"synthetic"}\n', encoding="utf-8")


def test_rehearsal_copies_to_new_private_destination_and_records_parity(tmp_path: Path) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "offline"
    make_storage(source)
    destination.mkdir(mode=0o700)

    result = rehearse(source, destination, source_stopped=True)

    output = Path(result.output)
    assert output.parent.parent == destination
    assert output.name == ".echobot"
    assert oct(output.stat().st_mode & 0o777) == "0o700"
    manifest = json.loads((output.parent / "verified.json").read_text())
    assert manifest["parity"]["sqlite"]["sessions.sqlite"]["sessions"] == 1
    assert manifest["parity"]["jsonl"]["events.jsonl"] == 1
    assert manifest["metrics"]["source_bytes"] == sum(p.stat().st_size for p in source.iterdir())
    assert manifest["metrics"]["file_count"] == 2
    assert manifest["metrics"]["restore_ms"] >= 0
    assert (output / "sessions.sqlite").exists()


def test_rehearsal_refuses_symlink_and_does_not_modify_source(tmp_path: Path) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "offline"
    make_storage(source)
    destination.mkdir(mode=0o700)
    (source / "escape").symlink_to(tmp_path)

    try:
        rehearse(source, destination, source_stopped=True)
    except ValueError as error:
        assert "unsafe" in str(error)
    else:
        raise AssertionError("expected unsafe source rejection")
    assert (source / "sessions.sqlite").exists()


def test_rehearsal_requires_explicit_stopped_assertion(tmp_path: Path) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "offline"
    make_storage(source)
    destination.mkdir(mode=0o700)
    try:
        rehearse(source, destination, source_stopped=False)
    except ValueError as error:
        assert "stopped" in str(error)
    else:
        raise AssertionError("expected stopped assertion")


def test_round_trip_real_stores_private_versions_and_tamper_detection(tmp_path):
    import pytest
    from echobot.app.services.character_versions import CharacterVersionStore
    from echobot.memory import MemoryScopeContext, ScopedMemoryService
    from echobot.models import LLMMessage
    from echobot.runtime.sessions import SessionStore
    from echobot.runtime.sqlite_sessions import SQLiteSessionStore
    from scripts.rehearse_recovery import restore, verify

    source = tmp_path / ".echobot"
    dest = tmp_path / "private"
    dest.mkdir(mode=0o700)
    source.mkdir()
    (source / "manifest.json").write_text("user-owned", encoding="utf-8")
    (source / "empty-dir").mkdir()
    for store in (SessionStore(source / "sessions"), SQLiteSessionStore(source / "sessions.sqlite3")):
        session = store.create_session("sample")
        session.history.append(LLMMessage(role="user", content="合成的測試句子"))
        store.save_session(session)
    memory = ScopedMemoryService(source / "memory.sqlite3", owner_user_id="owner")
    memory.create(content="測試記憶", scope_kind="session", scope_key="sample",
                  source_kind="test", source_ref="one", actor_user_id="owner", review_status="accepted")
    version = CharacterVersionStore(source).snapshot("小華", {"prompt": "合成提示"})
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    result = rehearse(source, dest, source_stopped=True)
    assert before == {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    backup = Path(result.backup)
    verify(backup)
    for restored in [Path(result.output), restore(backup, dest)]:
        assert (restored / "empty-dir").is_dir()
        assert (restored / "manifest.json").read_text() == "user-owned"
        for store in (SessionStore(restored / "sessions"), SQLiteSessionStore(restored / "sessions.sqlite3")):
            assert store.load_session("sample").history[0].content_text == "合成的測試句子"
        mem = ScopedMemoryService(restored / "memory.sqlite3", owner_user_id="owner")
        scope = MemoryScopeContext(owner_user_id="owner", session_name="sample")
        assert len(mem.search("測試記憶", context=scope)) == 1
        assert CharacterVersionStore(restored).get("小華", version["id"])["character"]["prompt"] == "合成提示"
    (backup / "storage" / "manifest.json").write_text("changed")
    with pytest.raises(ValueError):
        restore(backup, dest)


def test_recovery_rejects_destination_in_source_and_path_escape(tmp_path):
    import pytest
    from scripts.rehearse_recovery import verify

    source = tmp_path / ".echobot"
    make_storage(source)
    dest = tmp_path / "backup"
    dest.mkdir(mode=0o700)
    with pytest.raises(ValueError):
        rehearse(source, source, source_stopped=True)
    result = rehearse(source, dest, source_stopped=True)
    manifest = Path(result.backup) / "manifest.json"
    data = json.loads(manifest.read_text())
    data["files"]["../../outside"] = {"size": 0, "sha256": "x"}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        verify(Path(result.backup))
