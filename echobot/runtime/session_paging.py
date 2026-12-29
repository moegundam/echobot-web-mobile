from __future__ import annotations

import json
from typing import Any


def page_window(total: int, page: int, page_size: int) -> tuple[int, int]:
    """Return a 1-based clamped page and the corresponding zero-based offset."""
    if page_size < 1:
        raise ValueError("page_size must be positive")
    pages = max(1, (total + page_size - 1) // page_size)
    current = min(max(page, 1), pages)
    return current, (current - 1) * page_size


def session_matches(
    name: str,
    metadata: dict[str, Any] | None,
    *,
    query: str,
    mode: str,
) -> bool:
    """Match the same normalized summary fields exposed by the sessions API."""
    # Import after the runtime package has initialized; importing orchestration at
    # module load would make sessions part of its own import cycle.
    from ..orchestration import role_name_from_metadata, route_mode_from_metadata
    from ..session_metadata import (
        channel_integration_id_from_metadata,
        channel_type_from_metadata,
    )

    metadata = metadata if isinstance(metadata, dict) else {}
    requested_mode = str(mode or "").strip().lower()
    if requested_mode and route_mode_from_metadata(metadata) != requested_mode:
        return False
    needle = str(query or "").strip().casefold()
    if not needle:
        return True
    return any(
        needle in str(value or "").casefold()
        for value in (
            name,
            role_name_from_metadata(metadata),
            channel_type_from_metadata(metadata),
            channel_integration_id_from_metadata(metadata),
        )
    )


def sqlite_session_matches(
    name: object,
    metadata_json: object,
    query: object,
    mode: object,
) -> int:
    """SQLite UDF that keeps Unicode case-insensitive matching deterministic."""
    try:
        metadata = json.loads(str(metadata_json or "{}"))
    except (TypeError, ValueError):
        metadata = {}
    return int(
        session_matches(
            str(name or ""),
            metadata if isinstance(metadata, dict) else {},
            query=str(query or ""),
            mode=str(mode or ""),
        )
    )
