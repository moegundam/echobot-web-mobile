"""Standalone WP26 receiver. The M4 sends this module to python3 over SSH."""
from __future__ import annotations

import datetime
import errno
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from typing import BinaryIO


MOUNT = re.compile(rb"(?m)^      - [^\r\n]+:/source:ro(?=\r?$)")


def _read_compose(root: Path) -> bytes:
    compose = root / "compose.yaml"
    if compose.is_symlink() or not compose.is_file() or (root / "source").is_symlink():
        raise ValueError("Invalid WP26 snapshot target")
    contents = compose.read_bytes()
    if len(MOUNT.findall(contents)) != 1:
        raise ValueError("Expected one read-only source mount")
    return contents


def preflight(root: Path, source_bytes: int, entry_count: int) -> dict:
    """Account for block rounding, the backup and the staged Compose file."""
    if source_bytes < 0 or entry_count < 1:
        raise ValueError("Invalid source inventory")
    original = _read_compose(root)
    source_root = root / "source"
    paths = [root]
    if source_root.exists():
        if not source_root.is_dir():
            raise ValueError("Invalid source directory")
        paths.append(source_root)
    # Check the quota on the exact directories. The parent filesystem can have free space.
    available = min(shutil.disk_usage(path).free for path in paths)
    block = max(os.statvfs(path).f_frsize for path in paths)
    required = source_bytes + 2 * len(original) + (entry_count + 4) * block
    return {
        "project": root.name, "ready": available >= required,
        "available_bytes": available, "required_bytes": required,
    }


def stage_source(root: Path, source_bytes: int, entry_count: int, stream: BinaryIO) -> tuple[Path, Path]:
    """Recheck immediately before extraction. Never edit the active Compose file in place."""
    if not preflight(root, source_bytes, entry_count)["ready"]:
        raise OSError(errno.ENOSPC, "Insufficient WP26 source capacity")
    original = _read_compose(root)
    compose = root / "compose.yaml"
    mode = stat.S_IMODE(compose.stat().st_mode)
    source_root = root / "source"
    source_root.mkdir(exist_ok=True)
    snapshot = Path(tempfile.mkdtemp(prefix="m4-", dir=source_root))
    with tarfile.open(fileobj=stream, mode="r|gz") as archive:
        archive.extractall(snapshot, filter="data")
    entries = list(snapshot.rglob("*"))
    unpacked_bytes = sum(p.lstat().st_size for p in entries if p.is_symlink() or not p.is_dir())
    if len(entries) + 1 != entry_count or unpacked_bytes != source_bytes:
        raise ValueError("Snapshot does not match the M4 source inventory")
    if not (snapshot / "echobot/__main__.py").is_file():
        raise ValueError("Incomplete source snapshot")
    updated = MOUNT.sub(lambda _: b"      - " + os.fsencode(snapshot) + b":/source:ro", original)
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S%fZ")
    backup = compose.with_name(compose.name + ".bak-claude-" + stamp)
    with backup.open("xb") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(original)
        handle.flush()
        os.fsync(handle.fileno())
    with tempfile.NamedTemporaryFile(dir=root, prefix=".compose-", delete=False) as handle:
        candidate = Path(handle.name)
        os.fchmod(handle.fileno(), mode)
        handle.write(updated)
        handle.flush()
        os.fsync(handle.fileno())
    if _read_compose(root) != original:
        raise RuntimeError("Compose changed during transfer")
    os.replace(candidate, compose)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    return snapshot, backup


def main() -> None:
    project, operation, size, count = sys.argv[1:]
    if project not in {"echobot", "echobot-web-mobile"} or operation not in {"check", "sync"}:
        raise SystemExit("Invalid WP26 target")
    root = Path("/srv/echobot-dev") / project
    if operation == "check":
        print(json.dumps(preflight(root, int(size), int(count)), ensure_ascii=False))
        return
    snapshot, backup = stage_source(root, int(size), int(count), sys.stdin.buffer)
    result = subprocess.run(
        ["docker", "--host", f"unix:///run/user/{os.getuid()}/docker.sock", "compose", "-f",
         str(root / "compose.yaml"), "up", "-d", "--no-deps", "--no-build", "--pull", "never", "app"],
        capture_output=True,
    )
    if result.returncode:
        raise SystemExit(result.returncode)
    print(json.dumps({
        "result": "pass", "project": project, "snapshot": str(snapshot),
        "compose_backup": str(backup), "persistent_data": str(root / "data"),
        "health_verification_required": True,
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
