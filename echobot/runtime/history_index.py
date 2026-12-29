"""Transient history proofs. No messages, file handles or database rows are retained."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .sessions import ChatSession


@dataclass(frozen=True, slots=True)
class HistoryIndex:
    header: ChatSession
    count: int
    digest: bytes
    prefix_digest: bytes | None


class HistoryHasher:
    """Fingerprint stored rows without constructing a full conversation."""

    def __init__(self, prefix_count: int | None):
        self.count = 0
        self._digest = hashlib.sha256()
        self._prefix_count = prefix_count
        self._prefix = self._digest.digest() if prefix_count == 0 else None

    def add(self, raw: bytes) -> None:
        # Frame each row separately, including legacy JSON with embedded newlines.
        self._digest.update(len(raw).to_bytes(8, "big"))
        self._digest.update(raw)
        self.count += 1
        if self.count == self._prefix_count:
            self._prefix = self._digest.digest()

    def finish(self, header: ChatSession) -> HistoryIndex:
        return HistoryIndex(header, self.count, self._digest.digest(), self._prefix)
