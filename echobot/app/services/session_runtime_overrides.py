from __future__ import annotations

import json
import threading
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any

from ...atomic_files import atomic_write_text
from ...session_policy import SessionExecutionPolicy
from ...runtime.sessions import normalize_session_name


MAX_RUNTIME_OVERRIDE_VALUE_LENGTH = 2048
SESSION_POLICY_STORE_VERSION = 1


class SessionRuntimeOverrideService:
    """Session-scoped Console overrides with durable security policy.

    Model, voice, role, Live2D, and Stage overrides remain in memory and never
    write to Admin stores. Privacy Mode is persisted separately so a process
    restart cannot silently relax a Session security boundary.
    """

    def __init__(self, *, policy_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._overrides: dict[str, dict[str, Any]] = {}
        self._policy_path = Path(policy_path) if policy_path is not None else None
        self._policy_snapshots, self._policy_store_valid = self._load_policies()

    def set_override(self, session_name: str, override: dict[str, Any]) -> dict[str, Any]:
        normalized_session_name = normalize_session_name(session_name)
        cleaned = _clean_override(override)
        cleaned["updated_at"] = datetime.now().astimezone().isoformat(timespec="microseconds")
        with self._lock:
            if "privacy_mode" in cleaned:
                self._set_policy_locked(
                    normalized_session_name,
                    SessionExecutionPolicy(
                        privacy_mode=bool(cleaned["privacy_mode"]),
                    ),
                )
            self._overrides[normalized_session_name] = deepcopy(cleaned)
        return deepcopy(cleaned)

    def get_override(self, session_name: str) -> dict[str, Any]:
        normalized_session_name = normalize_session_name(session_name)
        with self._lock:
            override = deepcopy(self._overrides.get(normalized_session_name, {}))
            snapshot = self._policy_snapshots.get(normalized_session_name)
            if snapshot is not None:
                override["privacy_mode"] = SessionExecutionPolicy.from_snapshot(
                    snapshot,
                    fail_closed=True,
                ).privacy_mode
            elif not self._policy_store_valid:
                override["privacy_mode"] = True
            return override

    def get_policy(self, session_name: str) -> SessionExecutionPolicy:
        """Return durable security policy without exposing live UI state."""
        normalized_session_name = normalize_session_name(session_name)
        with self._lock:
            snapshot = self._policy_snapshots.get(normalized_session_name)
            if snapshot is not None:
                return SessionExecutionPolicy.from_snapshot(
                    snapshot,
                    fail_closed=True,
                )
            if not self._policy_store_valid:
                return SessionExecutionPolicy(privacy_mode=True)
            return SessionExecutionPolicy()

    def clear_override(self, session_name: str) -> None:
        normalized_session_name = normalize_session_name(session_name)
        with self._lock:
            self._remove_policy_locked(normalized_session_name)
            self._overrides.pop(normalized_session_name, None)

    def rename_override(self, old_name: str, new_name: str) -> None:
        normalized_old_name = normalize_session_name(old_name)
        normalized_new_name = normalize_session_name(new_name)
        if normalized_old_name == normalized_new_name:
            return
        with self._lock:
            next_snapshots = deepcopy(self._policy_snapshots)
            source_snapshot = next_snapshots.pop(normalized_old_name, None)
            next_snapshots.pop(normalized_new_name, None)
            if source_snapshot is None and not self._policy_store_valid:
                source_snapshot = SessionExecutionPolicy(
                    privacy_mode=True,
                ).to_snapshot()
            if source_snapshot is not None:
                next_snapshots[normalized_new_name] = source_snapshot
            self._write_policies_locked(next_snapshots)
            self._policy_snapshots = next_snapshots
            self._policy_store_valid = True

            source_override = self._overrides.pop(normalized_old_name, None)
            self._overrides.pop(normalized_new_name, None)
            if source_override is not None:
                self._overrides[normalized_new_name] = source_override

    def flush_policies(self) -> None:
        """Rewrite the in-memory policy state after an uncertain transaction."""
        with self._lock:
            self._write_policies_locked(deepcopy(self._policy_snapshots))

    def _load_policies(self) -> tuple[dict[str, dict[str, Any]], bool]:
        if self._policy_path is None or not self._policy_path.exists():
            return {}, True
        try:
            payload = json.loads(self._policy_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Session policy store must be an object")
            if payload.get("version") != SESSION_POLICY_STORE_VERSION:
                raise ValueError("Session policy store version is unsupported")
            raw_sessions = payload.get("sessions")
            if not isinstance(raw_sessions, dict):
                raise ValueError("Session policy store sessions must be an object")
            snapshots: dict[str, dict[str, Any]] = {}
            for raw_name, raw_snapshot in raw_sessions.items():
                normalized_name = normalize_session_name(str(raw_name))
                policy = SessionExecutionPolicy.from_snapshot(raw_snapshot)
                snapshots[normalized_name] = policy.to_snapshot()
            return snapshots, True
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return {}, False

    def _set_policy_locked(
        self,
        session_name: str,
        policy: SessionExecutionPolicy,
    ) -> None:
        next_snapshots = deepcopy(self._policy_snapshots)
        next_snapshots[session_name] = policy.to_snapshot()
        self._write_policies_locked(next_snapshots)
        self._policy_snapshots = next_snapshots
        self._policy_store_valid = True

    def _remove_policy_locked(self, session_name: str) -> None:
        if session_name not in self._policy_snapshots:
            return
        next_snapshots = deepcopy(self._policy_snapshots)
        next_snapshots.pop(session_name, None)
        self._write_policies_locked(next_snapshots)
        self._policy_snapshots = next_snapshots
        self._policy_store_valid = True

    def _write_policies_locked(
        self,
        snapshots: dict[str, dict[str, Any]],
    ) -> None:
        if self._policy_path is None:
            return
        atomic_write_text(
            self._policy_path,
            json.dumps(
                {
                    "version": SESSION_POLICY_STORE_VERSION,
                    "sessions": snapshots,
                },
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )

    def clear_profile_references(
        self,
        profile_id: str,
        field_names: tuple[str, ...],
    ) -> int:
        """Remove deleted profile IDs from every ephemeral Session override."""
        normalized_profile_id = str(profile_id or "").strip()
        normalized_fields = tuple(
            field_name
            for field_name in field_names
            if field_name in {
                "model_profile_id",
                "llm_model_id",
                "voice_profile_id",
                "live2d_model_id",
            }
        )
        if not normalized_profile_id or not normalized_fields:
            return 0

        cleared = 0
        with self._lock:
            for session_name in list(self._overrides):
                override = self._overrides[session_name]
                changed = False
                for field_name in normalized_fields:
                    if str(override.get(field_name) or "") == normalized_profile_id:
                        override.pop(field_name, None)
                        changed = True
                if not changed:
                    continue
                cleared += 1
                if set(override).issubset({"updated_at"}):
                    self._overrides.pop(session_name, None)
                    continue
                override["updated_at"] = datetime.now().astimezone().isoformat(
                    timespec="microseconds",
                )
        return cleared


def _clean_override(override: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    if "privacy_mode" in override:
        privacy_mode = override["privacy_mode"]
        if not isinstance(privacy_mode, bool):
            raise ValueError("Session privacy_mode must be a boolean")
        cleaned["privacy_mode"] = privacy_mode
    role_name = _clean_text(override.get("role_name"), max_length=128)
    if role_name:
        cleaned["role_name"] = role_name
    route_mode = _clean_text(override.get("route_mode"), max_length=32)
    if route_mode:
        cleaned["route_mode"] = route_mode
    for field_name in (
        "model_profile_id",
        "llm_model_id",
        "voice_profile_id",
        "live2d_model_id",
    ):
        value = _clean_text(override.get(field_name), max_length=128)
        if value:
            cleaned[field_name] = value

    for section_name in ("tts", "asr", "live2d"):
        section = override.get(section_name)
        if not isinstance(section, dict):
            continue
        cleaned_section = {
            key: _clean_text(value)
            for key, value in section.items()
            if _clean_text(value)
        }
        if cleaned_section:
            cleaned[section_name] = cleaned_section
    stage = _clean_stage_override(override.get("stage"))
    if stage:
        cleaned["stage"] = stage
    return cleaned


def _clean_text(value: object, *, max_length: int = MAX_RUNTIME_OVERRIDE_VALUE_LENGTH) -> str:
    text = str(value or "").strip()
    if len(text) > max_length:
        raise ValueError("Session runtime override value is too large")
    return text


def _clean_stage_override(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}

    background = _clean_stage_background(value.get("background"))
    if not background:
        return {}
    return {"background": background}


def _clean_stage_background(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}

    background = {
        "key": _clean_text(value.get("key"), max_length=128) or "default",
        "label": _clean_text(value.get("label"), max_length=256),
        "url": _clean_text(value.get("url")),
        "kind": _clean_text(value.get("kind"), max_length=64) or "none",
        "transform": _clean_stage_background_transform(value.get("transform")),
    }
    return background


def _clean_stage_background_transform(value: object) -> dict[str, float]:
    transform = value if isinstance(value, dict) else {}
    return {
        "positionX": _clean_float(transform.get("positionX"), default=50, minimum=0, maximum=100),
        "positionY": _clean_float(transform.get("positionY"), default=50, minimum=0, maximum=100),
        "scale": _clean_float(transform.get("scale"), default=100, minimum=60, maximum=200),
    }


def _clean_float(
    value: object,
    *,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number < minimum:
        number = minimum
    if number > maximum:
        number = maximum
    return round(number, 2)
