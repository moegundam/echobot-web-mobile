from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

from ..atomic_files import atomic_write_text, durable_unlink
from ..runtime.sessions import normalize_session_name


DEFAULT_SESSION_DELETION_JOURNAL_PATH = Path(".echobot/session_deletions.json")
_JOURNAL_VERSION = 1
_STAGES = (
    "core_deleted",
    "runtime_finalized",
    "routes_cleaned",
    "delivery_cleaned",
)


class SessionDeletionJournalError(RuntimeError):
    """Raised when the durable deletion journal cannot be trusted."""


class SessionDeletionPendingError(RuntimeError):
    """Raised while a Session name is reserved by a pending deletion."""


@dataclass(frozen=True, slots=True)
class SessionDeletionRecord:
    """Non-secret state required to finish one Session deletion safely."""

    session_name: str
    core_deleted: bool = False
    runtime_finalized: bool = False
    routes_cleaned: bool = False
    delivery_cleaned: bool = False

    @property
    def is_complete(self) -> bool:
        return all(getattr(self, stage) for stage in _STAGES)

    def with_stage(self, stage: str) -> "SessionDeletionRecord":
        if stage not in _STAGES:
            raise ValueError("Unknown Session deletion stage")
        stage_index = _STAGES.index(stage)
        if any(not getattr(self, prerequisite) for prerequisite in _STAGES[:stage_index]):
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        return SessionDeletionRecord(
            session_name=self.session_name,
            core_deleted=self.core_deleted or stage == "core_deleted",
            runtime_finalized=self.runtime_finalized or stage == "runtime_finalized",
            routes_cleaned=self.routes_cleaned or stage == "routes_cleaned",
            delivery_cleaned=self.delivery_cleaned or stage == "delivery_cleaned",
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "session_name": self.session_name,
            "core_deleted": self.core_deleted,
            "runtime_finalized": self.runtime_finalized,
            "routes_cleaned": self.routes_cleaned,
            "delivery_cleaned": self.delivery_cleaned,
        }

    @classmethod
    def from_dict(cls, name: str, value: object) -> "SessionDeletionRecord":
        if not isinstance(value, dict):
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        session_name = normalize_session_name(str(value.get("session_name", "")))
        if session_name != normalize_session_name(name):
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        stage_values: dict[str, bool] = {}
        for stage in _STAGES:
            raw_value = value.get(stage)
            if not isinstance(raw_value, bool):
                raise SessionDeletionJournalError("Session deletion journal is invalid")
            stage_values[stage] = raw_value
        if (
            (stage_values["runtime_finalized"] and not stage_values["core_deleted"])
            or (
                stage_values["routes_cleaned"]
                and not (
                    stage_values["core_deleted"]
                    and stage_values["runtime_finalized"]
                )
            )
            or (
                stage_values["delivery_cleaned"]
                and not (
                    stage_values["core_deleted"]
                    and stage_values["runtime_finalized"]
                    and stage_values["routes_cleaned"]
                )
            )
        ):
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        return cls(session_name=session_name, **stage_values)


class SessionDeletionJournal:
    """Atomically persists deletion progress and reserves pending names."""

    def __init__(
        self,
        path: str | Path = DEFAULT_SESSION_DELETION_JOURNAL_PATH,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._records: dict[str, SessionDeletionRecord] = {}
        self._load()

    def get(self, session_name: str) -> SessionDeletionRecord | None:
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            return self._records.get(normalized_name)

    def pending_names(self) -> list[str]:
        with self._lock:
            return sorted(self._records)

    def ensure_available(self, session_name: str) -> None:
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            if normalized_name in self._records:
                raise SessionDeletionPendingError(
                    "Session deletion is still pending",
                )

    def begin(self, session_name: str) -> SessionDeletionRecord:
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is not None:
                return record
            record = SessionDeletionRecord(session_name=normalized_name)
            self._records[normalized_name] = record
            self._save()
            return record

    def mark_stage(self, session_name: str, stage: str) -> SessionDeletionRecord:
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None:
                raise SessionDeletionJournalError("Session deletion journal is invalid")
            updated = record.with_stage(stage)
            if updated != record:
                self._records[normalized_name] = updated
                self._save()
            return updated

    def abandon_before_core_deletion(self, session_name: str) -> None:
        """Remove a fresh tombstone when pre-delete cleanup did not run."""
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None or record.core_deleted:
                return
            self._records.pop(normalized_name)
            self._save()

    def clear_completed(self, session_name: str) -> None:
        normalized_name = normalize_session_name(session_name)
        with self._lock:
            record = self._records.get(normalized_name)
            if record is None:
                return
            if not record.is_complete:
                raise SessionDeletionJournalError("Session deletion journal is invalid")
            self._records.pop(normalized_name)
            self._save()

    def _load(self) -> None:
        if self.path.is_symlink():
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        if not self.path.exists():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SessionDeletionJournalError("Session deletion journal is invalid") from exc
        if not isinstance(payload, dict) or payload.get("version") != _JOURNAL_VERSION:
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        raw_records = payload.get("deletions")
        if not isinstance(raw_records, dict):
            raise SessionDeletionJournalError("Session deletion journal is invalid")
        records: dict[str, SessionDeletionRecord] = {}
        try:
            for name, value in raw_records.items():
                if not isinstance(name, str):
                    raise SessionDeletionJournalError(
                        "Session deletion journal is invalid",
                    )
                record = SessionDeletionRecord.from_dict(name, value)
                if record.session_name in records:
                    raise SessionDeletionJournalError(
                        "Session deletion journal is invalid",
                    )
                records[record.session_name] = record
        except (TypeError, ValueError) as exc:
            raise SessionDeletionJournalError("Session deletion journal is invalid") from exc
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
    "DEFAULT_SESSION_DELETION_JOURNAL_PATH",
    "SessionDeletionJournal",
    "SessionDeletionJournalError",
    "SessionDeletionPendingError",
    "SessionDeletionRecord",
]
