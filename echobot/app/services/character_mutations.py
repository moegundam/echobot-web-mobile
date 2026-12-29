from __future__ import annotations

import asyncio
import json
import threading
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Any

from ...atomic_files import atomic_write_text, durable_unlink
from ...concurrency import AsyncReentrantLock
from ...naming import normalize_name_token
from ...orchestration import DEFAULT_ROLE_NAME, normalize_role_name
from .character_profiles import normalize_emotion_maps


DEFAULT_CHARACTER_MUTATION_JOURNAL_NAME = "character_mutations.json"
_JOURNAL_VERSION = 1
_MAX_JOURNAL_BYTES = 256 * 1024
_MAX_PROMPT_LENGTH = 64 * 1024
_MAX_BINDING_VALUE_LENGTH = 2048
_OPERATIONS = frozenset({"create", "update", "import"})
_RUNTIME_BINDING_FIELDS = frozenset(
    {
        "model_profile_id",
        "llm_model_id",
        "voice_profile_id",
        "live2d_model_id",
        "default_channel_type",
        "default_channel_integration_id",
    }
)


class CharacterMutationRollbackError(RuntimeError):
    """Preserve both the failed mutation and its failed compensation."""

    def __init__(
        self,
        operation: str,
        original_error: BaseException,
        rollback_error: BaseException,
    ) -> None:
        self.operation = operation
        self.original_error = original_error
        self.rollback_error = rollback_error
        super().__init__(
            f"Character {operation} failed and rollback was incomplete: "
            f"{type(rollback_error).__name__}: {rollback_error}",
        )


def durable_character_mutation(method):
    """Serialize Character writes and let an in-flight transaction finish on cancel."""

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async def run_transaction():
            lock = getattr(self._runtime, "session_binding_lock", None)
            if lock is None:
                return await method(self, *args, **kwargs)
            if not isinstance(lock, AsyncReentrantLock):
                raise TypeError(
                    "Character mutations require AsyncReentrantLock for "
                    "session_binding_lock",
                )
            async with lock:
                return await method(self, *args, **kwargs)

        task = asyncio.create_task(run_transaction())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as cancellation:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise cancellation

    return wrapped


class CharacterMutationJournalError(RuntimeError):
    """Raised when a pending Character mutation cannot be trusted."""


class CharacterMutationPendingError(RuntimeError):
    """Raised when a new mutation is attempted before recovery completes."""


@dataclass(frozen=True, slots=True)
class CharacterMutationRecord:
    operation: str
    target_role_name: str
    original_role_name: str | None
    original_prompt: str | None
    emotion_maps: list[dict[str, str]]
    runtime_bindings: dict[str, str]
    model_profile_id: str
    mutation_started: bool = False
    committed: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "operation": self.operation,
            "target_role_name": self.target_role_name,
            "original_role_name": self.original_role_name,
            "original_prompt": self.original_prompt,
            "emotion_maps": deepcopy(self.emotion_maps),
            "runtime_bindings": dict(self.runtime_bindings),
            "model_profile_id": self.model_profile_id,
            "mutation_started": self.mutation_started,
            "committed": self.committed,
        }

    @classmethod
    def from_dict(cls, value: object) -> "CharacterMutationRecord":
        if not isinstance(value, dict):
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        operation = value.get("operation")
        if operation not in _OPERATIONS:
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        target_role_name = _required_role_name(value.get("target_role_name"))
        original_role_name = _optional_role_name(value.get("original_role_name"))
        original_prompt = _optional_prompt(value.get("original_prompt"))
        if (original_role_name is None) != (original_prompt is None):
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        try:
            emotion_maps = normalize_emotion_maps(value.get("emotion_maps", []))
        except (TypeError, ValueError) as exc:
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            ) from exc
        runtime_bindings = _runtime_bindings(value.get("runtime_bindings"))
        model_profile_id = _bounded_text(value.get("model_profile_id"), 2048)
        mutation_started = value.get("mutation_started")
        committed = value.get("committed")
        if not isinstance(mutation_started, bool) or not isinstance(committed, bool):
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        if committed and not mutation_started:
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        return cls(
            operation=str(operation),
            target_role_name=target_role_name,
            original_role_name=original_role_name,
            original_prompt=original_prompt,
            emotion_maps=emotion_maps,
            runtime_bindings=runtime_bindings,
            model_profile_id=model_profile_id,
            mutation_started=mutation_started,
            committed=committed,
        )


class CharacterMutationJournal:
    """Persist the snapshot needed to roll back one interrupted mutation."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._record: CharacterMutationRecord | None = None
        self._load()

    def get(self) -> CharacterMutationRecord | None:
        with self._lock:
            return deepcopy(self._record)

    def begin(
        self,
        *,
        operation: str,
        target_role_name: str,
        original_role_name: str | None,
        original_prompt: str | None,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> CharacterMutationRecord:
        record = CharacterMutationRecord.from_dict(
            {
                "operation": operation,
                "target_role_name": target_role_name,
                "original_role_name": original_role_name,
                "original_prompt": original_prompt,
                "emotion_maps": emotion_maps,
                "runtime_bindings": runtime_bindings,
                "model_profile_id": model_profile_id,
                "mutation_started": False,
                "committed": False,
            }
        )
        with self._lock:
            if self._record is not None:
                if not self._record.committed:
                    raise CharacterMutationPendingError(
                        "Character mutation recovery is still pending",
                    )
                self._clear_unlocked()
            self._save_record_unlocked(record)
            self._record = record
            return deepcopy(record)

    def mark_mutation_started(self) -> CharacterMutationRecord:
        with self._lock:
            if self._record is None or self._record.committed:
                raise CharacterMutationJournalError(
                    "Character mutation journal is invalid",
                )
            record = replace(self._record, mutation_started=True)
            self._save_record_unlocked(record)
            self._record = record
            return deepcopy(record)

    def mark_committed(self) -> CharacterMutationRecord:
        with self._lock:
            if self._record is None or not self._record.mutation_started:
                raise CharacterMutationJournalError(
                    "Character mutation journal is invalid",
                )
            record = replace(self._record, committed=True)
            self._save_record_unlocked(record)
            self._record = record
            return deepcopy(record)

    def clear_committed(self) -> None:
        with self._lock:
            if self._record is None:
                return
            if not self._record.committed:
                raise CharacterMutationJournalError(
                    "Character mutation journal is invalid",
                )
            self._clear_unlocked()

    def clear_rolled_back(self) -> None:
        with self._lock:
            if self._record is None:
                return
            if self._record.committed:
                raise CharacterMutationJournalError(
                    "Character mutation journal is invalid",
                )
            self._clear_unlocked()

    def _load(self) -> None:
        if self.path.is_symlink():
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        if not self.path.exists():
            return
        try:
            if self.path.stat().st_size > _MAX_JOURNAL_BYTES:
                raise CharacterMutationJournalError(
                    "Character mutation journal is invalid",
                )
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except CharacterMutationJournalError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            ) from exc
        if not isinstance(payload, dict) or payload.get("version") != _JOURNAL_VERSION:
            raise CharacterMutationJournalError(
                "Character mutation journal is invalid",
            )
        self._record = CharacterMutationRecord.from_dict(payload.get("mutation"))

    def _save_record_unlocked(self, record: CharacterMutationRecord) -> None:
        payload = {
            "version": _JOURNAL_VERSION,
            "mutation": record.to_dict(),
        }
        atomic_write_text(
            self.path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )

    def _clear_unlocked(self) -> None:
        durable_unlink(self.path)
        self._record = None


def _required_role_name(value: Any) -> str:
    raw_name = str(value or "").strip()
    if not normalize_name_token(raw_name):
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    normalized = normalize_role_name(raw_name)
    if normalized == DEFAULT_ROLE_NAME:
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    return normalized


def _optional_role_name(value: Any) -> str | None:
    if value is None:
        return None
    return _required_role_name(value)


def _optional_prompt(value: Any) -> str | None:
    if value is None:
        return None
    prompt = str(value)
    if not prompt or len(prompt) > _MAX_PROMPT_LENGTH:
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    return prompt


def _runtime_bindings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    if any(key not in _RUNTIME_BINDING_FIELDS for key in value):
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    return {
        str(key): _bounded_text(raw_value, _MAX_BINDING_VALUE_LENGTH)
        for key, raw_value in value.items()
    }


def _bounded_text(value: Any, limit: int) -> str:
    cleaned = str(value or "").strip()
    if len(cleaned) > limit:
        raise CharacterMutationJournalError(
            "Character mutation journal is invalid",
        )
    return cleaned


__all__ = [
    "CharacterMutationJournal",
    "CharacterMutationJournalError",
    "CharacterMutationPendingError",
    "CharacterMutationRecord",
    "DEFAULT_CHARACTER_MUTATION_JOURNAL_NAME",
]
