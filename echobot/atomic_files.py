from __future__ import annotations

import os
import uuid
from pathlib import Path


class AtomicWriteCommitUncertainError(OSError):
    """Raised after replace when directory durability cannot be confirmed."""

    def __init__(self, path: Path, cause: BaseException) -> None:
        super().__init__(
            f"Atomic write replaced {path}, but directory fsync failed: {cause}"
        )
        self.path = path


class DurableUnlinkCommitUncertainError(OSError):
    """Raised after unlink when directory durability cannot be confirmed."""

    def __init__(self, path: Path, cause: BaseException) -> None:
        super().__init__(
            f"Unlink removed {path}, but directory fsync failed: {cause}"
        )
        self.path = path


def atomic_write_text(
    path: str | Path,
    content: str,
    *,
    mode: int = 0o600,
) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(
        temporary,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        mode,
    )
    replaced = False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        replaced = True
        try:
            _fsync_directory(target.parent)
        except BaseException as exc:
            raise AtomicWriteCommitUncertainError(target, exc) from exc
    except BaseException:
        if not replaced:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        raise


def durable_unlink(path: str | Path) -> None:
    target = Path(path)
    try:
        target.unlink()
    except FileNotFoundError:
        return

    try:
        _fsync_directory(target.parent)
    except BaseException as exc:
        raise DurableUnlinkCommitUncertainError(target, exc) from exc


def _fsync_directory(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(path, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


__all__ = [
    "AtomicWriteCommitUncertainError",
    "DurableUnlinkCommitUncertainError",
    "atomic_write_text",
    "durable_unlink",
]
