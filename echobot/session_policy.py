from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any


SESSION_POLICY_VERSION = 1


@dataclass(frozen=True, slots=True)
class SessionExecutionPolicy:
    """Effective runtime restrictions for one Session turn."""

    privacy_mode: bool = False

    @property
    def revision(self) -> str:
        encoded = json.dumps(
            self.to_snapshot(),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return f"policy-{hashlib.sha256(encoded).hexdigest()[:16]}"

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "version": SESSION_POLICY_VERSION,
            "privacy_mode": self.privacy_mode,
        }

    @classmethod
    def from_override(cls, override: object) -> "SessionExecutionPolicy":
        if not isinstance(override, dict):
            return cls()
        value = override.get("privacy_mode", False)
        if not isinstance(value, bool):
            raise ValueError("Session privacy_mode must be a boolean")
        return cls(privacy_mode=value)

    @classmethod
    def from_snapshot(
        cls,
        snapshot: object,
        *,
        fail_closed: bool = False,
    ) -> "SessionExecutionPolicy":
        try:
            if not isinstance(snapshot, dict):
                raise ValueError("Session policy snapshot must be an object")
            if snapshot.get("version") != SESSION_POLICY_VERSION:
                raise ValueError("Session policy snapshot version is unsupported")
            if set(snapshot) != {"version", "privacy_mode"}:
                raise ValueError("Session policy snapshot fields are invalid")
            privacy_mode = snapshot.get("privacy_mode")
            if not isinstance(privacy_mode, bool):
                raise ValueError("Session policy privacy_mode must be a boolean")
            return cls(privacy_mode=privacy_mode)
        except ValueError:
            if fail_closed:
                return cls(privacy_mode=True)
            raise

    def strictest(self, other: "SessionExecutionPolicy") -> "SessionExecutionPolicy":
        return SessionExecutionPolicy(
            privacy_mode=self.privacy_mode or other.privacy_mode,
        )


__all__ = ["SESSION_POLICY_VERSION", "SessionExecutionPolicy"]
