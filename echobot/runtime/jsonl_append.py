"""Copy-on-write append for large canonical JSONL session files.

The JSONL header is deliberately kept as the first record for compatibility.
Appending in place would make an updated header and new messages visible as two
separate writes, so this helper only replaces a private clone after every byte
of the old message prefix has been checked.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

from ..atomic_files import AtomicWriteCommitUncertainError


MINIMUM_CLONE_SIZE = 64 * 1024


def try_copy_on_write_append(path: Path, lines: list[bytes]) -> bool:
    """Append canonical lines through a reflink clone, or leave ``path`` alone."""
    try:
        before = path.read_bytes()
    except OSError:
        return False
    if len(before) < MINIMUM_CLONE_SIZE or not before.endswith(b"\n"):
        return False
    old_lines = before.splitlines()
    if len(old_lines) < 2 or len(lines) <= len(old_lines):
        return False
    if len(old_lines[0]) != len(lines[0]):
        return False
    if old_lines[1:] != lines[1:len(old_lines)]:
        return False

    clone = path.with_name(f".{path.name}.{uuid4().hex}.append")
    replaced = False
    try:
        if not clone_file(path, clone):
            return False
        if clone.read_bytes() != before:
            return False
        with clone.open("r+b") as handle:
            handle.write(lines[0] + b"\n")
            handle.seek(0, os.SEEK_END)
            for line in lines[len(old_lines):]:
                handle.write(line + b"\n")
            handle.flush()
            os.fchmod(handle.fileno(), 0o600)
            os.fsync(handle.fileno())
        os.replace(clone, path)
        replaced = True
        try:
            _fsync_directory(path.parent)
        except BaseException as exc:
            raise AtomicWriteCommitUncertainError(path, exc) from exc
        return True
    except AtomicWriteCommitUncertainError:
        raise
    except OSError:
        return False
    finally:
        if not replaced:
            try:
                clone.unlink()
            except FileNotFoundError:
                pass


def clone_file(source: Path, destination: Path) -> bool:
    """Use the platform reflink form without involving a shell."""
    if sys.platform == "darwin":
        command = ["/bin/cp", "-c", str(source.resolve()), str(destination.resolve())]
    elif sys.platform.startswith("linux"):
        command = ["/bin/cp", "--reflink=always", "--", str(source.resolve()), str(destination.resolve())]
    else:
        return False
    completed = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return completed.returncode == 0 and destination.is_file()


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
