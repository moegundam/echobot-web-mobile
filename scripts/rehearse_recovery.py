#!/usr/bin/env python3
"""Create a private offline backup and prove it can be opened in a fresh directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import stat
from time import perf_counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RehearsalResult:
    backup: str
    output: str


def _directory(path: Path) -> Path:
    if path.is_symlink() or not path.is_dir():
        raise ValueError("unsafe directory")
    return path.resolve(strict=True)


def _private_output(root: Path, source: Path) -> Path:
    target = _directory(root)
    if target.is_relative_to(source) or target.stat().st_mode & 0o077:
        raise ValueError("use an independent, private destination root")
    return target


def _new_directory(parent: Path, label: str) -> Path:
    path = parent / f"{label}-{secrets.token_hex(8)}"
    path.mkdir(mode=0o700)
    return path


def _inventory(root: Path) -> dict:
    """Read all entries, including empty directories. Never follow symlinks."""
    files = {}
    directories = []
    for item in sorted(root.iterdir()):
        info = item.lstat()
        if stat.S_ISDIR(info.st_mode):
            child = _inventory(item)
            directories.append(item.name)
            directories.extend(f"{item.name}/{name}" for name in child["directories"])
            files.update({f"{item.name}/{name}": meta for name, meta in child["files"].items()})
        elif stat.S_ISREG(info.st_mode):
            with os.fdopen(os.open(item, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            files[item.name] = {"size": info.st_size, "sha256": digest}
        else:
            raise ValueError("unsafe symlink or special file")
    return {"format": 1, "files": files, "directories": directories}


def _check_space(parent: Path, inventory: dict, copies: int) -> None:
    size = sum(max(4096, item["size"]) for item in inventory["files"].values())
    if shutil.disk_usage(parent).free < copies * size + 1024 * 1024:
        raise ValueError("insufficient destination space")


def _copy(source: Path, target: Path, inventory: dict) -> None:
    target.mkdir(mode=0o700)
    for name in inventory["directories"]:
        (target / name).mkdir(mode=0o700)
    for name in inventory["files"]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(source / name, flags), "rb") as reader:
            if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                raise ValueError("unsafe source file")
            descriptor = os.open(target / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(descriptor, "wb") as writer:
                shutil.copyfileobj(reader, writer, length=1024 * 1024)
                writer.flush()
                os.fsync(writer.fileno())
    if _inventory(target) != inventory:
        raise ValueError("copy did not match source")


def _write(path: Path, value: dict) -> None:
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as writer:
        json.dump(value, writer, ensure_ascii=False, sort_keys=True)
        writer.flush()
        os.fsync(writer.fileno())


def verify(backup: Path) -> dict:
    """Rebuild paths from disk first. Never use paths supplied by an untrusted manifest."""
    root = _directory(backup)
    manifest = root / "manifest.json"
    if manifest.is_symlink() or not manifest.is_file() or (root / "FAILED.json").exists():
        raise ValueError("unusable backup manifest")
    inventory = _inventory(_directory(root / "storage"))
    if json.loads(manifest.read_text(encoding="utf-8")) != inventory:
        raise ValueError("backup checksum or inventory mismatch")
    return inventory


def _sqlite_counts(path: Path) -> dict[str, int]:
    # Only open the new rehearsal copy. SQLite may create a private WAL shared-memory file.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as database:
        database.execute("pragma trusted_schema=off")
        database.execute("pragma query_only=on")
        if database.execute("pragma integrity_check").fetchall() != [("ok",)]:
            raise ValueError("SQLite integrity check failed")
        counts = {}
        for (name,) in database.execute("select name from sqlite_master where type='table'"):
            if not name.startswith("sqlite_"):
                quoted = '"' + name.replace('"', '""') + '"'
                counts[name] = database.execute(f"select count(*) from {quoted}").fetchone()[0]
        return counts


def _validate_storage(root: Path, inventory: dict) -> dict:
    parity = {"sqlite": {}, "jsonl": {}}
    for name in inventory["files"]:
        path = root / name
        with path.open("rb") as stream:
            sqlite = stream.read(16) == b"SQLite format 3\x00"
        if sqlite:
            parity["sqlite"][name] = _sqlite_counts(path)
        elif path.suffix == ".jsonl":
            count = 0
            with path.open(encoding="utf-8") as stream:
                for line in stream:
                    if line.strip():
                        if not isinstance(json.loads(line), dict):
                            raise ValueError("invalid JSONL record")
                        count += 1
            parity["jsonl"][name] = count
    return parity


def restore(backup: Path, destination_root: Path) -> Path:
    """Verify, restore to a brand-new workspace and validate before marking success."""
    started = perf_counter()
    backup = _directory(backup)
    destination = _private_output(destination_root, backup)
    inventory = verify(backup)
    _check_space(destination, inventory, 1)
    parent = _new_directory(destination, "restored")
    output = parent / ".echobot"
    try:
        _copy(backup / "storage", output, inventory)
        parity = _validate_storage(output, inventory)
        metrics = {
            "source_bytes": sum(entry["size"] for entry in inventory["files"].values()),
            "file_count": len(inventory["files"]),
            "restore_ms": round((perf_counter() - started) * 1000, 3),
        }
        _write(parent / "verified.json", {"format": 1, "parity": parity, "metrics": metrics})
    except Exception:
        _write(parent / "FAILED.json", {"status": "failed"})
        raise
    return output


def rehearse(source: Path, destination_root: Path, *, source_stopped: bool) -> RehearsalResult:
    if not source_stopped:
        raise ValueError("source must be explicitly confirmed stopped")
    source = _directory(source)
    if source.name != ".echobot":
        raise ValueError("source must be a .echobot directory")
    destination = _private_output(destination_root, source)
    before = _inventory(source)
    if not before["files"]:
        raise ValueError("empty source")
    _check_space(destination, before, 2)
    backup = _new_directory(destination, "backup")
    try:
        _copy(source, backup / "storage", before)
        if _inventory(source) != before:
            raise ValueError("source changed during rehearsal")
        _write(backup / "manifest.json", before)
    except Exception:
        _write(backup / "FAILED.json", {"status": "failed"})
        raise
    output = restore(backup, destination)
    return RehearsalResult(backup=str(backup), output=str(output))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", type=Path)
    mode.add_argument("--verify", type=Path)
    mode.add_argument("--restore", type=Path)
    parser.add_argument("--destination-root", type=Path)
    parser.add_argument("--source-stopped", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify:
            print("Verified file count", len(verify(args.verify)["files"]))
            return 0
        if not args.destination_root:
            parser.error("--destination-root is required")
        if args.restore:
            output = restore(args.restore, args.destination_root)
        else:
            result = rehearse(args.source, args.destination_root, source_stopped=args.source_stopped)
            print("Backup", Path(result.backup).name)
            output = Path(result.output)
        print("Verified rehearsal", output.parent.name)
    except (OSError, ValueError, sqlite3.Error):
        parser.exit(1, "Recovery incomplete. Check source, destination permissions, space and integrity.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
