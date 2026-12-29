"""Offline recovery rehearsal coverage for the complete private storage footprint."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from scripts import rehearse_recovery as recovery


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _sqlite(path: Path, schema: str, rows: list[tuple[object, ...]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(path) as database:
        database.executescript(schema)
        placeholders = ", ".join("?" for _ in rows[0])
        database.executemany(f"insert into records values ({placeholders})", rows)


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _complete_storage(root: Path) -> None:
    root.mkdir(mode=0o700)
    (root / "attachments/files").mkdir(mode=0o700, parents=True)
    (root / "attachments/files/receipt.bin").write_bytes(b"synthetic attachment\x00")
    _write_json(root / "attachments/meta/receipt.json", {"attachment_id": "receipt", "name": "receipt.bin"})
    _write_json(root / "channels.json", {"integrations": [{"id": "test-channel", "type": "discord"}]})
    _write_json(root / "model_profiles.json", {"active_profile_id": "test", "profiles": {"test": {"label": "Synthetic"}}})
    _write_json(root / "character_versions/analyst/20260101010101000000-0123456789abcdef0123456789abcdef.json", {"name": "analyst", "prompt": "synthetic version"})
    _write_json(root / "jobs/jobs.json", {"jobs": [
        {"job_id": "approved", "status": "running", "pending_approval": None, "approved_tool_dispatches": [{"tool_call_id": "call-1"}]},
        {"job_id": "pending", "status": "waiting", "pending_approval": {"approval_id": "approval-1"}},
    ]})
    (root / "sessions").mkdir(mode=0o700)
    (root / "sessions/chat.jsonl").write_text(
        '{"role":"user","content":"persisted conversation"}\n'
        '{"role":"assistant","content":"persisted answer"}\n',
        encoding="utf-8",
    )
    _sqlite(
        root / "memory.sqlite3",
        "create table records (memory_id text, review_status text, content text);",
        [("approved-memory", "accepted", "approved synthetic memory"), ("pending-memory", "pending", "pending synthetic memory")],
    )
    _sqlite(
        root / "approvals/approvals.sqlite3",
        "create table records (approval_id text, status text, job_id text);",
        [("approval-1", "pending", "pending"), ("approval-2", "approved", "approved")],
    )


def test_rehearsal_round_trips_full_private_footprint_without_source_mutation(tmp_path: Path) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "recovery"
    destination.mkdir(mode=0o700)
    _complete_storage(source)
    before = _snapshot(source)

    result = recovery.rehearse(source, destination, source_stopped=True)

    restored = Path(result.output)
    assert _snapshot(restored) == before
    assert _snapshot(source) == before
    parity = json.loads((restored.parent / "verified.json").read_text(encoding="utf-8"))["parity"]
    assert parity["jsonl"]["sessions/chat.jsonl"] == 2
    assert parity["sqlite"]["memory.sqlite3"]["records"] == 2
    assert parity["sqlite"]["approvals/approvals.sqlite3"]["records"] == 2


def test_interrupted_backup_marks_only_private_destination_and_never_overwrites_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "recovery"
    destination.mkdir(mode=0o700)
    _complete_storage(source)
    before = _snapshot(source)

    def interrupted_copy(_source: Path, target: Path, _inventory: dict) -> None:
        target.mkdir(mode=0o700)
        (target / "partial").write_text("incomplete", encoding="utf-8")
        raise InterruptedError("synthetic interruption")

    monkeypatch.setattr(recovery, "_copy", interrupted_copy)
    with pytest.raises(InterruptedError):
        recovery.rehearse(source, destination, source_stopped=True)

    backups = list(destination.glob("backup-*"))
    assert len(backups) == 1
    assert (backups[0] / "FAILED.json").is_file()
    assert _snapshot(source) == before


def test_invalid_jsonl_fails_restore_without_modifying_source(tmp_path: Path) -> None:
    source = tmp_path / ".echobot"
    destination = tmp_path / "recovery"
    destination.mkdir(mode=0o700)
    _complete_storage(source)
    corrupted = source / "sessions/chat.jsonl"
    corrupted.write_text('{"role":"user"}\nnot-json\n', encoding="utf-8")
    before = _snapshot(source)

    with pytest.raises(json.JSONDecodeError):
        recovery.rehearse(source, destination, source_stopped=True)

    restored = list(destination.glob("restored-*"))
    assert len(restored) == 1
    assert (restored[0] / "FAILED.json").is_file()
    assert _snapshot(source) == before



def test_restore_uses_committed_wal_after_process_interruption(tmp_path):
    """Crashing only the fixture process leaves a real WAL and a pending transaction."""
    from contextlib import closing
    import subprocess
    import sys

    source = tmp_path / ".echobot"
    source.mkdir(mode=0o700)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    database = source / "pending.sqlite3"
    subprocess.run([sys.executable, "-c", """
import os
import sqlite3
import sys
db = sqlite3.connect(sys.argv[1])
assert db.execute("pragma journal_mode=WAL").fetchone()[0] == "wal"
db.execute("pragma wal_autocheckpoint=0")
db.execute("create table events (message text)")
db.execute("insert into events values ('committed')")
db.commit()
db.execute("insert into events values ('not committed')")
os._exit(0)
""", str(database)], check=True, timeout=15)
    assert (source / "pending.sqlite3-wal").stat().st_size
    before = _snapshot(source)
    result = recovery.rehearse(source, private, source_stopped=True)
    with closing(sqlite3.connect(Path(result.output) / database.name)) as restored:
        assert restored.execute("pragma integrity_check").fetchall() == [("ok",)]
        assert restored.execute("select * from events").fetchall() == [("committed",)]
    assert _snapshot(source) == before
    assert recovery.verify(Path(result.backup))["files"]["pending.sqlite3-wal"]["size"] > 0
