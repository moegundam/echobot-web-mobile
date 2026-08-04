from __future__ import annotations

from typing import Any, Mapping


TRUSTED_SHARED_SESSION_METADATA_KEY = "echobot_internal_shared_session"


def trusted_shared_session_metadata(
    session_name: str,
    *,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Mark a server-authorized request to use the shared Session runtime."""
    next_metadata = dict(metadata or {})
    normalized_session_name = str(session_name or "").strip()
    next_metadata["session_name"] = normalized_session_name
    if normalized_session_name:
        next_metadata[TRUSTED_SHARED_SESSION_METADATA_KEY] = True
    else:
        next_metadata.pop(TRUSTED_SHARED_SESSION_METADATA_KEY, None)
    return next_metadata


def is_trusted_shared_session_request(metadata: Mapping[str, Any]) -> bool:
    return bool(
        str(metadata.get("session_name") or "").strip()
        and metadata.get(TRUSTED_SHARED_SESSION_METADATA_KEY) is True
    )


__all__ = [
    "TRUSTED_SHARED_SESSION_METADATA_KEY",
    "is_trusted_shared_session_request",
    "trusted_shared_session_metadata",
]
