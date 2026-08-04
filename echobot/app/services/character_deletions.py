from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

from ...atomic_files import atomic_write_text, durable_unlink
from ...orchestration import normalize_role_name


DEFAULT_CHARACTER_DELETION_JOURNAL_NAME = "character_deletions.json"
_JOURNAL_VERSION = 1
_STAGES = (
    "role_deleted",
    "memory_deleted",
    "settings_deleted",
)


class CharacterDeletionJournalError(RuntimeError):
    """Raised when the durable Character deletion journal cannot be trusted."""


class CharacterDeletionPendingError(RuntimeError):
    """Raised while a Character name is reserved by a pending deletion."""


@dataclass(frozen=True, slots=True)
class CharacterDeletionRecord:
    """Non-secret progress required to finish one Character deletion."""

    role_name: str
    role_deleted: bool = False
    memory_deleted: bool = False
    settings_deleted: bool = False

    @property
    def is_complete(self) -> bool:
        return all(getattr(self, stage) for stage in _STAGES)

    def with_stage(self, stage: str) -> "CharacterDeletionRecord":
        if stage not in _STAGES:
            raise ValueError("Unknown Character deletion stage")
        stage_index = _STAGES.index(stage)
        if any(not getattr(self, prerequisite) for prerequisite in _STAGES[:stage_index]):
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        return CharacterDeletionRecord(
            role_name=self.role_name,
            role_deleted=self.role_deleted or stage == "role_deleted",
            memory_deleted=self.memory_deleted or stage == "memory_deleted",
            settings_deleted=self.settings_deleted or stage == "settings_deleted",
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "role_name": self.role_name,
            "role_deleted": self.role_deleted,
            "memory_deleted": self.memory_deleted,
            "settings_deleted": self.settings_deleted,
        }

    @classmethod
    def from_dict(cls, name: str, value: object) -> "CharacterDeletionRecord":
        if not isinstance(value, dict):
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        role_name = normalize_role_name(str(value.get("role_name", "")))
        if role_name != normalize_role_name(name):
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        stages: dict[str, bool] = {}
        for stage in _STAGES:
            raw_value = value.get(stage)
            if not isinstance(raw_value, bool):
                raise CharacterDeletionJournalError(
                    "Character deletion journal is invalid",
                )
            stages[stage] = raw_value
        if (
            (stages["memory_deleted"] and not stages["role_deleted"])
            or (
                stages["settings_deleted"]
                and not (stages["role_deleted"] and stages["memory_deleted"])
            )
        ):
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        return cls(role_name=role_name, **stages)


class CharacterDeletionJournal:
    """Atomically persists monotonic Character deletion progress."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, CharacterDeletionRecord] = {}
        self._load()

    def get(self, role_name: str) -> CharacterDeletionRecord | None:
        normalized_name = normalize_role_name(role_name)
        with self._lock:
            return self._records.get(normalized_name)

    def pending_names(self) -> list[str]:
        with self._lock:
            return sorted(self._records)

    def ensure_available(self, role_name: str) -> None:
        normalized_name = normalize_role_name(role_name)
        with self._lock:
            if normalized_name in self._records:
                raise CharacterDeletionPendingError(
                    "Character deletion is still pending",
                )

    def begin(self, role_name: str) -> CharacterDeletionRecord:
        normalized_name = normalize_role_name(role_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is not None:
                return record
            record = CharacterDeletionRecord(role_name=normalized_name)
            self._records[normalized_name] = record
            self._save()
            return record

    def mark_stage(self, role_name: str, stage: str) -> CharacterDeletionRecord:
        normalized_name = normalize_role_name(role_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None:
                raise CharacterDeletionJournalError(
                    "Character deletion journal is invalid",
                )
            updated = record.with_stage(stage)
            if updated != record:
                self._records[normalized_name] = updated
                self._save()
            return updated

    def abandon_before_role_deletion(self, role_name: str) -> None:
        """Release a fresh tombstone after a confirmed pre-commit failure."""

        normalized_name = normalize_role_name(role_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None or record.role_deleted:
                return
            self._records.pop(normalized_name)
            self._save()

    def clear_completed(self, role_name: str) -> None:
        normalized_name = normalize_role_name(role_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None:
                return
            if not record.is_complete:
                raise CharacterDeletionJournalError(
                    "Character deletion journal is invalid",
                )
            self._records.pop(normalized_name)
            self._save()

    def _load(self) -> None:
        if self.path.is_symlink():
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            ) from exc
        if not isinstance(payload, dict) or payload.get("version") != _JOURNAL_VERSION:
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        raw_records = payload.get("deletions")
        if not isinstance(raw_records, dict):
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            )
        records: dict[str, CharacterDeletionRecord] = {}
        try:
            for name, value in raw_records.items():
                if not isinstance(name, str):
                    raise CharacterDeletionJournalError(
                        "Character deletion journal is invalid",
                    )
                record = CharacterDeletionRecord.from_dict(name, value)
                if record.role_name in records:
                    raise CharacterDeletionJournalError(
                        "Character deletion journal is invalid",
                    )
                records[record.role_name] = record
        except (TypeError, ValueError) as exc:
            raise CharacterDeletionJournalError(
                "Character deletion journal is invalid",
            ) from exc
        self._records = records

    def _save(self) -> None:
        if not self._records:
            durable_unlink(self.path)
            return
        payload = {
            "version": _JOURNAL_VERSION,
            "deletions": {
                name: record.to_dict()
                for name, record in sorted(self._records.items())
            },
        }
        atomic_write_text(
            self.path,
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            mode=0o600,
        )


__all__ = [
    "CharacterDeletionJournal",
    "CharacterDeletionJournalError",
    "CharacterDeletionPendingError",
    "CharacterDeletionRecord",
    "DEFAULT_CHARACTER_DELETION_JOURNAL_NAME",
]
