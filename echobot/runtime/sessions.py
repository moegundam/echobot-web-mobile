from __future__ import annotations

import json
import os
from collections import OrderedDict
from copy import deepcopy
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Sequence

from ..atomic_files import atomic_write_text, durable_unlink
from ..models import LLMMessage, ToolCall, normalize_message_content
from ..naming import normalize_name_token
from ..session_contracts import MAX_SESSION_NAME_LENGTH
from .history_index import HistoryHasher, HistoryIndex
from .jsonl_append import try_copy_on_write_append
from .session_paging import page_window, session_matches


_HISTORY_STRIDE = 64


@dataclass(slots=True)
class ChatSession:
    name: str
    history: list[LLMMessage]
    updated_at: str
    compressed_summary: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SessionInfo:
    name: str
    message_count: int
    updated_at: str
    metadata: dict[str, Any] = field(default_factory=dict)


class SessionStore:
    def __init__(self, base_dir: str | Path = ".echobot/sessions") -> None:
        self.base_dir = Path(base_dir)
        self.index_file = self.base_dir / "index.jsonl"
        self._lock = threading.RLock()
        self._summaries: dict[str, tuple[tuple[int, ...], SessionInfo]] = {}
        self._page_rows: tuple[SessionInfo, ...] | None = None
        # Sparse offsets only. Do not cache prompts or attachment contents.
        self._offsets: OrderedDict[Path, tuple[tuple[int, ...], list[int]]] = OrderedDict()
        self._cache_summaries = os.getenv("ECHOBOT_SESSION_INDEX", "1").lower() not in {"0", "false", "off"}

    def load_current_session(self) -> ChatSession:
        with self._lock:
            current_name, current_revision = self.get_current_session_pointer()
            if current_name and self.has_session(current_name):
                return self.load_session(current_name)
            if current_name:
                self.compare_and_set_current_session(
                    current_name,
                    None,
                    expected_revision=current_revision,
                )

            remaining = self.list_sessions()
            if remaining:
                replacement = self.load_session(remaining[0].name)
                self.set_current_session(replacement.name)
                return replacement

            default_session = self.load_or_create_session("default")
            self.set_current_session(default_session.name)
            return default_session

    def load_or_create_session(self, name: str) -> ChatSession:
        with self._lock:
            normalized_name = normalize_session_name(name)
            path = self._session_path(normalized_name)
            if path.exists():
                return self.load_session(normalized_name)

            session = ChatSession(
                name=normalized_name,
                history=[],
                updated_at=_now_text(),
                compressed_summary="",
            )
            self.save_session(session)
            return session

    def create_session(self, name: str | None = None) -> ChatSession:
        with self._lock:
            session_name = (
                normalize_session_name(name) if name else self._generate_session_name()
            )
            path = self._session_path(session_name)
            if path.exists():
                raise ValueError(f"Session already exists: {session_name}")

            session = ChatSession(
                name=session_name,
                history=[],
                updated_at=_now_text(),
                compressed_summary="",
            )
            self.save_session(session)
            self.set_current_session(session.name)
            return session

    def load_session(self, name: str) -> ChatSession:
        with self._lock:
            normalized_name = normalize_session_name(name)
            path = self._session_path(normalized_name)
            if not path.exists():
                raise ValueError(f"Session not found: {normalized_name}")

            records = self._read_jsonl_records(path)
            if not records:
                raise ValueError(f"Session file is empty: {normalized_name}")

            metadata = records[0]
            if metadata.get("type") != "session":
                raise ValueError(f"Invalid session metadata: {normalized_name}")

            history: list[LLMMessage] = []
            for record in records[1:]:
                if record.get("type") != "message":
                    continue

                message_data = dict(record)
                message_data.pop("type", None)
                history.append(message_from_dict(message_data))

            session = _session_header(metadata, normalized_name)
            session.history = history
            return session

    def save_session(self, session: ChatSession) -> None:
        with self._lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            session.updated_at = _now_text()

            records: list[dict[str, Any]] = [
                {
                    "type": "session",
                    "name": session.name,
                    "updated_at": session.updated_at,
                    "compressed_summary": session.compressed_summary,
                    "metadata": dict(session.metadata),
                }
            ]
            for message in session.history:
                records.append(
                    {
                        "type": "message",
                        **message_to_dict(message),
                    }
                )

            self._summaries.pop(self._session_path(session.name).name, None)
            self._page_rows = None
            lines = [json.dumps(record, ensure_ascii=False) for record in records]
            path = self._session_path(session.name)
            encoded_lines = [line.encode("utf-8") for line in lines]
            if not try_copy_on_write_append(path, encoded_lines):
                atomic_write_text(path, "\n".join(lines) + "\n")

    def delete_session(self, name: str) -> None:
        with self._lock:
            path = self._session_path(name)
            self._summaries.pop(path.name, None)
            self._page_rows = None
            if path.exists():
                path.unlink()

    def rename_session(self, old_name: str, new_name: str) -> ChatSession:
        with self._lock:
            normalized_old_name = normalize_session_name(old_name)
            normalized_new_name = normalize_session_name(new_name)

            session = self.load_session(normalized_old_name)
            if normalized_old_name == normalized_new_name:
                return session

            new_path = self._session_path(normalized_new_name)
            if new_path.exists():
                raise ValueError(f"Session already exists: {normalized_new_name}")

            current_name = self.get_current_session_name()
            old_path = self._session_path(normalized_old_name)

            session.name = normalized_new_name
            self.save_session(session)

            self._summaries.pop(old_path.name, None)
            self._page_rows = None
            if old_path.exists():
                old_path.unlink()

            if current_name == normalized_old_name:
                self.set_current_session(normalized_new_name)

            return session

    def set_current_session(self, name: str) -> None:
        with self._lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            _, current_revision = self.get_current_session_pointer()
            record = {
                "current_session": normalize_session_name(name),
                "revision": current_revision + 1,
            }
            atomic_write_text(
                self.index_file,
                json.dumps(record, ensure_ascii=False) + "\n",
            )

    def compare_and_set_current_session(
        self,
        expected_name: str,
        next_name: str | None,
        *,
        expected_revision: int | None = None,
    ) -> bool:
        with self._lock:
            expected = normalize_session_name(expected_name)
            current_name, current_revision = self.get_current_session_pointer()
            if current_name != expected:
                return False
            if (
                expected_revision is not None
                and current_revision != expected_revision
            ):
                return False

            if next_name is None:
                durable_unlink(self.index_file)
                return True

            normalized_next = normalize_session_name(next_name)
            if not self._session_path(normalized_next).exists():
                raise ValueError(f"Session not found: {normalized_next}")
            self.set_current_session(normalized_next)
            return True

    def repair_current_session_after_deletion(
        self,
        deleted_name: str,
    ) -> ChatSession | None:
        with self._lock:
            normalized_deleted = normalize_session_name(deleted_name)
            if self.get_current_session_name() != normalized_deleted:
                return None

            remaining = self.list_sessions()
            if remaining:
                replacement = self.load_session(remaining[0].name)
            else:
                replacement = self.load_or_create_session("default")
            self.set_current_session(replacement.name)
            return replacement

    def get_current_session_name(self) -> str | None:
        current_name, _ = self.get_current_session_pointer()
        return current_name

    def get_current_session_pointer(self) -> tuple[str | None, int]:
        with self._lock:
            if not self.index_file.exists():
                return None, 0

            records = self._read_jsonl_records(self.index_file)
            if not records:
                return None, 0

            current_name = str(records[0].get("current_session", "")).strip()
            try:
                revision = max(int(records[0].get("revision", 0)), 0)
            except (TypeError, ValueError):
                revision = 0
            return current_name or None, revision

    @staticmethod
    def _file_stamp(path: Path) -> tuple[int, ...]:
        return SessionStore._stat_key(path.stat())

    @staticmethod
    def _stat_key(stat: os.stat_result) -> tuple[int, ...]:
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def session_stamp(self, name: str) -> tuple[int, ...] | None:
        with self._lock:
            try:
                return self._file_stamp(self._session_path(name))
            except FileNotFoundError:
                return None

    @staticmethod
    def _sort_page_rows(rows: Sequence[SessionInfo]) -> tuple[SessionInfo, ...]:
        ordered = sorted(rows, key=lambda item: item.name)
        ordered.sort(key=lambda item: item.updated_at, reverse=True)
        return tuple(ordered)

    def _indexed_summaries(self, *, page_order: bool = False) -> Sequence[SessionInfo]:
        """Caller holds the store lock. Cached objects must not escape this store."""
        current = {}
        summaries = {}
        unchanged = True
        try:
            entries = os.scandir(self.base_dir)
        except FileNotFoundError:
            self._summaries = {}
            self._page_rows = None
            return []
        with entries:
            for entry in entries:
                name = entry.name
                if not name.endswith(".jsonl") or name == self.index_file.name:
                    continue
                try:
                    # Stat every entry on every pass to see writes by other processes.
                    # Materialize a Path only when the cached summary is stale.
                    stamp = self._stat_key(entry.stat())
                    cached = self._summaries.get(name)
                    if cached and cached[0] == stamp:
                        current[name] = cached
                        summaries[name] = cached[1]
                        continue
                    unchanged = False
                    path = self.base_dir / name
                    info = self._read_jsonl_summary(path)
                    if info is None:
                        continue
                    # A DirEntry caches its stat. Recheck the path after reading.
                    if self._cache_summaries and self._file_stamp(path) == stamp:
                        current[name] = (stamp, info)
                    summaries[name] = info
                except FileNotFoundError:
                    continue
        if not unchanged or len(current) != len(self._summaries):
            self._page_rows = None
        self._summaries = current
        if page_order:
            if self._page_rows is not None:
                return self._page_rows
            # Preserve filename order even for duplicate names in imported files.
            ordered = self._sort_page_rows([summaries[name] for name in sorted(summaries)])
            if self._cache_summaries and len(current) == len(summaries):
                self._page_rows = ordered
            return ordered
        # Legacy list order breaks equal timestamps by filename, not header.
        return [summaries[name] for name in sorted(summaries)]

    def list_sessions(self) -> list[SessionInfo]:
        with self._lock:
            summaries = sorted(self._indexed_summaries(), key=lambda item: item.updated_at, reverse=True)
            return [deepcopy(item) for item in summaries]

    def session_page(
        self, *, query: str, mode: str, page: int, page_size: int, excluded: set[str],
    ) -> tuple[list[SessionInfo], int, int]:
        with self._lock:
            rows = [
                row for row in self._indexed_summaries(page_order=True)
                if row.name not in excluded and (
                    not (query or mode) or session_matches(row.name, row.metadata, query=query, mode=mode)
                )
            ]
            current, offset = page_window(len(rows), page, page_size)
            return [deepcopy(row) for row in rows[offset:offset + page_size]], len(rows), current

    def _read_jsonl_summary(self, path: Path) -> SessionInfo | None:
        """Stream one file for its header and message count, never retaining history."""
        metadata: dict[str, Any] | None = None
        message_count = 0
        for record, _ in self._scan_jsonl(path):
            if metadata is None:
                if record.get("type") != "session":
                    return None
                metadata = record
                continue
            if record.get("type") == "message":
                message_count += 1
        if metadata is None:
            return None
        return SessionInfo(
            name=str(metadata.get("name", path.stem)),
            message_count=message_count,
            updated_at=str(metadata.get("updated_at", "")),
            metadata=_read_metadata(metadata.get("metadata")),
        )

    def has_session(self, name: str) -> bool:
        with self._lock:
            return self._session_path(name).exists()

    def _session_path(self, name: str) -> Path:
        return self.base_dir / f"{normalize_session_name(name)}.jsonl"

    def _generate_session_name(self) -> str:
        prefix = datetime.now().strftime("session-%Y%m%d-%H%M%S")
        candidate = prefix
        counter = 1

        while self._session_path(candidate).exists():
            counter += 1
            candidate = f"{prefix}-{counter}"

        return candidate

    def _read_jsonl_records(self, path: Path) -> list[dict[str, Any]]:
        return [record for record, _ in self._scan_jsonl(path)]

    def _scan_jsonl(self, path: Path) -> Iterator[tuple[dict[str, Any], bytes]]:
        stamp = self._file_stamp(path)
        offsets = []
        position = 0
        count = 0
        indexable = path != self.index_file and self._cache_summaries
        for line in _binary_lines(path):
            start = position
            position += len(line)
            if line.endswith(b"\r"):
                indexable = False  # legacy CR-only file
            if not line.strip():
                continue
            data = json.loads(line.decode("utf-8"))
            if isinstance(data, dict):
                if indexable and data.get("type") == "message":
                    if count % _HISTORY_STRIDE == 0:
                        offsets.append(start)
                    count += 1
                yield data, line
        if offsets and indexable and len(offsets) <= 4096:
            self._offsets[path] = stamp, offsets
            self._offsets.move_to_end(path)
            if len(self._offsets) > 16:
                self._offsets.popitem(last=False)

    def history_index(self, name: str, prefix_count: int | None) -> HistoryIndex | None:
        """Scan once for sparse offsets and a proof, without keeping decoded messages."""
        if not self._cache_summaries:
            return None
        name = normalize_session_name(name)
        path = self._session_path(name)
        with self._lock:
            records = self._scan_jsonl(path)
            metadata, _ = next(records, ({}, b""))
            if metadata.get("type") != "session":
                raise ValueError(f"Invalid session metadata: {name}")
            hasher = HistoryHasher(prefix_count)
            for record, raw in records:
                if record.get("type") == "message":
                    hasher.add(raw.rstrip(b"\r\n"))
            return hasher.finish(_session_header(metadata, name))

    def history_slice(self, name: str, start: int, end: int) -> list[LLMMessage] | None:
        """Read only the requested raw positions for an unchanged, indexed file."""
        path = self._session_path(normalize_session_name(name))
        with self._lock:
            entry = self._offsets.get(path)
            block = start // _HISTORY_STRIDE
            if not entry or block >= len(entry[1]) or self._file_stamp(path) != entry[0]:
                return None
            index = block * _HISTORY_STRIDE
            result = []
            with path.open("rb") as source:
                source.seek(entry[1][block])
                for line in source:
                    if not line.strip():
                        continue
                    record = json.loads(line.decode("utf-8"))
                    if not isinstance(record, dict) or record.pop("type", None) != "message":
                        continue
                    if index >= start:
                        result.append(message_from_dict(record))
                    index += 1
                    if index == end:
                        return result
            return None


def _binary_lines(path: Path) -> Iterator[bytes]:
    with path.open("rb") as source:
        for line in source:
            if b"\r" in line:
                yield from line.splitlines(keepends=True)
            else:
                yield line


def _session_header(metadata: dict[str, Any], name: str) -> ChatSession:
    return ChatSession(
        name=str(metadata.get("name", name)),
        history=[],
        updated_at=str(metadata.get("updated_at", "")),
        compressed_summary=str(metadata.get("compressed_summary", "")),
        metadata=_read_metadata(metadata.get("metadata")),
    )


def normalize_session_name(name: str) -> str:
    raw_name = str(name or "").strip()
    if not raw_name:
        raise ValueError("Session name cannot be empty")
    if len(raw_name) > MAX_SESSION_NAME_LENGTH:
        raise ValueError(
            f"Session name must be {MAX_SESSION_NAME_LENGTH} characters or fewer",
        )

    normalized = normalize_name_token(raw_name)
    if not normalized:
        raise ValueError("Session name must contain letters, digits, hyphen, or underscore")
    if len(normalized) > MAX_SESSION_NAME_LENGTH:
        raise ValueError(
            f"Session name must be {MAX_SESSION_NAME_LENGTH} characters or fewer",
        )

    return normalized


def message_to_dict(message: LLMMessage) -> dict[str, Any]:
    data: dict[str, Any] = {
        "role": message.role,
        "content": normalize_message_content(message.content),
        "name": message.name,
        "tool_call_id": message.tool_call_id,
        "tool_calls": [
            {
                "id": tool_call.id,
                "name": tool_call.name,
                "arguments": tool_call.arguments,
            }
            for tool_call in message.tool_calls
        ],
    }
    if message.role == "assistant" and message.reasoning_content:
        data["reasoning_content"] = message.reasoning_content
        data["reasoning_field"] = message.reasoning_field
    return data


def message_from_dict(data: dict[str, Any]) -> LLMMessage:
    return LLMMessage(
        role=str(data.get("role", "user")),  # type: ignore[arg-type]
        content=normalize_message_content(data.get("content", "")),
        name=_read_optional_text(data.get("name")),
        tool_call_id=_read_optional_text(data.get("tool_call_id")),
        tool_calls=[
            ToolCall(
                id=str(item.get("id", "")),
                name=str(item.get("name", "")),
                arguments=str(item.get("arguments", "")),
            )
            for item in data.get("tool_calls", [])
        ],
        reasoning_content=str(
            data.get("reasoning_content") or data.get("reasoning") or ""
        ),
        reasoning_field=_read_reasoning_field(data.get("reasoning_field")),
    )


def _read_optional_text(value: Any) -> str | None:
    if value is None:
        return None

    text = str(value).strip()
    return text or None


def _read_reasoning_field(value: Any) -> str:
    text = str(value or "").strip()
    if text == "reasoning":
        return "reasoning"
    return "reasoning_content"


def _read_metadata(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return dict(value)


def _now_text() -> str:
    # A revision can be saved more than once within a second. Keep the stored
    # timestamp precise enough for other repository instances to observe it.
    return datetime.now().astimezone().isoformat(timespec="microseconds")
