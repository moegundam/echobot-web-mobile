from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence, Set
from typing import Any


REDACTED_TEXT = "[REDACTED]"
CYCLE_MARKER = "[CYCLE]"
DEPTH_LIMIT_MARKER = "[MAX_DEPTH]"
ITEM_LIMIT_MARKER = "[TRUNCATED_ITEMS]"
OBJECT_MARKER = "[OBJECT]"

_JSON_START_END_PAIRS = {
    ("{", "}"),
    ("[", "]"),
    ('"', '"'),
}
_CAMEL_WORD_BOUNDARY = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_CASE_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_OPENAI_TOKEN_PREFIX = "".join(("s", "k", "-"))
_GITHUB_CLASSIC_TOKEN_PREFIX = "".join(("g", "h", "p", "_"))
_GITHUB_FINE_GRAINED_TOKEN_PREFIX = "".join(("github", "_", "pat", "_"))
_AWS_ACCESS_KEY_PREFIX = "".join(("A", "K", "I", "A"))
_PRIVATE_KEY_LABEL = " ".join(("PRIVATE", "KEY"))
_AUTHORIZATION_PATTERN = re.compile(
    r"(?i)\b(authorization\b\s*[:=]?\s*(?:bearer|basic)\s+)([^\s,;]+)"
)
_OPENAI_TOKEN_PATTERN = re.compile(
    rf"\b{re.escape(_OPENAI_TOKEN_PREFIX)}[A-Za-z0-9][A-Za-z0-9_-]{{10,}}\b"
)
_GITHUB_CLASSIC_TOKEN_PATTERN = re.compile(
    rf"\b{re.escape(_GITHUB_CLASSIC_TOKEN_PREFIX)}[A-Za-z0-9]{{10,}}\b"
)
_GITHUB_FINE_GRAINED_TOKEN_PATTERN = re.compile(
    rf"\b{re.escape(_GITHUB_FINE_GRAINED_TOKEN_PREFIX)}[A-Za-z0-9_]{{10,}}\b"
)
_TELEGRAM_BOT_TOKEN_PATTERN = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b")
_AWS_ACCESS_KEY_PATTERN = re.compile(
    rf"\b{re.escape(_AWS_ACCESS_KEY_PREFIX)}[0-9A-Z]{{16}}\b"
)
_PEM_PRIVATE_KEY_PATTERN = re.compile(
    "".join(
        (
            "-----BEGIN ",
            r"[A-Z ]*",
            re.escape(_PRIVATE_KEY_LABEL),
            "-----",
            r".*?",
            "-----END ",
            r"[A-Z ]*",
            re.escape(_PRIVATE_KEY_LABEL),
            "-----",
        )
    ),
    re.DOTALL,
)
_TRUNCATED_SUFFIX = "[TRUNCATED]"
_SECRET_KEY_PARTS = {
    ("api", "key"),
    ("access", "token"),
    ("token",),
    ("password",),
    ("authorization",),
    ("cookie",),
    ("credential",),
    ("credentials",),
    ("secret",),
    ("private", "key"),
    ("webhook", "url"),
    ("bot", "token"),
    ("client", "secret"),
}
_NON_SECRET_KEY_PARTS = {
    ("max", "token"),
    ("max", "tokens"),
    ("token", "budget"),
    ("token", "count"),
    ("token", "limit"),
}
_METADATA_SUFFIXES = (
    "_configured",
    "_digest",
    "_ref",
)


def sanitize_for_persistence(
    value: Any,
    *,
    max_depth: int = 6,
    max_items: int = 100,
    max_string_bytes: int = 4096,
    preserve_secret_references: bool = True,
) -> Any:
    return _sanitize_value(
        value,
        depth=0,
        seen=set(),
        max_depth=max(0, int(max_depth)),
        max_items=max(0, int(max_items)),
        max_string_bytes=max(1, int(max_string_bytes)),
        preserve_secret_references=bool(preserve_secret_references),
    )


def _sanitize_value(
    value: Any,
    *,
    depth: int,
    seen: set[int],
    max_depth: int,
    max_items: int,
    max_string_bytes: int,
    preserve_secret_references: bool,
) -> Any:
    if isinstance(value, str):
        return _sanitize_string(
            value,
            depth=depth,
            seen=seen,
            max_depth=max_depth,
            max_items=max_items,
            max_string_bytes=max_string_bytes,
            preserve_secret_references=preserve_secret_references,
        )
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, Mapping):
        return _sanitize_mapping(
            value,
            depth=depth,
            seen=seen,
            max_depth=max_depth,
            max_items=max_items,
            max_string_bytes=max_string_bytes,
            preserve_secret_references=preserve_secret_references,
        )
    if isinstance(value, (bytes, bytearray, memoryview)):
        return OBJECT_MARKER
    if isinstance(value, Set):
        return _sanitize_sequence(
            list(value),
            depth=depth,
            seen=seen,
            max_depth=max_depth,
            max_items=max_items,
            max_string_bytes=max_string_bytes,
            preserve_secret_references=preserve_secret_references,
        )
    if isinstance(value, Sequence):
        return _sanitize_sequence(
            value,
            depth=depth,
            seen=seen,
            max_depth=max_depth,
            max_items=max_items,
            max_string_bytes=max_string_bytes,
            preserve_secret_references=preserve_secret_references,
        )
    return OBJECT_MARKER


def _sanitize_mapping(
    value: Mapping[Any, Any],
    *,
    depth: int,
    seen: set[int],
    max_depth: int,
    max_items: int,
    max_string_bytes: int,
    preserve_secret_references: bool,
) -> dict[str, Any] | str:
    if depth >= max_depth:
        return DEPTH_LIMIT_MARKER
    marker = _remember_container(value, seen)
    if marker is not None:
        return marker
    try:
        sanitized: dict[str, Any] = {}
        for index, (raw_key, raw_value) in enumerate(value.items()):
            if index >= max_items:
                sanitized["__truncated_items__"] = ITEM_LIMIT_MARKER
                break
            key = _safe_key_text(raw_key)
            normalized_key = _normalize_key(key)
            if _is_secret_key(
                normalized_key,
                preserve_secret_references=preserve_secret_references,
            ):
                sanitized[key] = REDACTED_TEXT
                continue
            sanitized[key] = _sanitize_value(
                raw_value,
                depth=depth + 1,
                seen=seen,
                max_depth=max_depth,
                max_items=max_items,
                max_string_bytes=max_string_bytes,
                preserve_secret_references=preserve_secret_references,
            )
        return sanitized
    finally:
        seen.remove(id(value))


def _sanitize_sequence(
    value: Sequence[Any],
    *,
    depth: int,
    seen: set[int],
    max_depth: int,
    max_items: int,
    max_string_bytes: int,
    preserve_secret_references: bool,
) -> list[Any] | str:
    if depth >= max_depth:
        return DEPTH_LIMIT_MARKER
    marker = _remember_container(value, seen)
    if marker is not None:
        return marker
    try:
        items: list[Any] = []
        for index, item in enumerate(value):
            if index >= max_items:
                items.append(ITEM_LIMIT_MARKER)
                break
            items.append(
                _sanitize_value(
                    item,
                    depth=depth + 1,
                    seen=seen,
                    max_depth=max_depth,
                    max_items=max_items,
                    max_string_bytes=max_string_bytes,
                    preserve_secret_references=preserve_secret_references,
                )
            )
        return items
    finally:
        seen.remove(id(value))


def _remember_container(value: object, seen: set[int]) -> str | None:
    value_id = id(value)
    if value_id in seen:
        return CYCLE_MARKER
    seen.add(value_id)
    return None


def _sanitize_string(
    value: str,
    *,
    depth: int,
    seen: set[int],
    max_depth: int,
    max_items: int,
    max_string_bytes: int,
    preserve_secret_references: bool,
) -> str:
    if _oversized_json_candidate(value, max_string_bytes=max_string_bytes):
        return _trim_string(REDACTED_TEXT, max_string_bytes=max_string_bytes)
    sanitized = _sanitize_inline_patterns(value)
    json_sanitized = _sanitize_json_string(
        sanitized,
        depth=depth,
        seen=seen,
        max_depth=max_depth,
        max_items=max_items,
        max_string_bytes=max_string_bytes,
        preserve_secret_references=preserve_secret_references,
    )
    if json_sanitized is not None:
        sanitized = json_sanitized
    return _trim_string(sanitized, max_string_bytes=max_string_bytes)


def _oversized_json_candidate(value: str, *, max_string_bytes: int) -> bool:
    first = next((character for character in value if not character.isspace()), "")
    last = next((character for character in reversed(value) if not character.isspace()), "")
    if (first, last) not in _JSON_START_END_PAIRS:
        return False
    if len(value) > max_string_bytes:
        return True
    return len(value.encode("utf-8")) > max_string_bytes


def _sanitize_json_string(
    value: str,
    *,
    depth: int,
    seen: set[int],
    max_depth: int,
    max_items: int,
    max_string_bytes: int,
    preserve_secret_references: bool,
) -> str | None:
    candidate = value.strip()
    if len(candidate) < 2 or (candidate[0], candidate[-1]) not in _JSON_START_END_PAIRS:
        return None
    if depth >= max_depth:
        return _trim_string(REDACTED_TEXT, max_string_bytes=max_string_bytes)
    try:
        decoded = json.loads(value)
    except (json.JSONDecodeError, RecursionError, ValueError):
        return None
    if not isinstance(decoded, (dict, list, str)):
        return None

    sanitized = _sanitize_value(
        decoded,
        depth=depth + 1,
        seen=seen,
        max_depth=max_depth,
        max_items=max_items,
        max_string_bytes=max_string_bytes,
        preserve_secret_references=preserve_secret_references,
    )
    if sanitized == decoded:
        return value
    return json.dumps(
        sanitized,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _sanitize_inline_patterns(value: str) -> str:
    sanitized = _PEM_PRIVATE_KEY_PATTERN.sub(REDACTED_TEXT, value)
    sanitized = _AUTHORIZATION_PATTERN.sub(r"\1" + REDACTED_TEXT, sanitized)
    for pattern in (
        _OPENAI_TOKEN_PATTERN,
        _GITHUB_CLASSIC_TOKEN_PATTERN,
        _GITHUB_FINE_GRAINED_TOKEN_PATTERN,
        _TELEGRAM_BOT_TOKEN_PATTERN,
        _AWS_ACCESS_KEY_PATTERN,
    ):
        sanitized = pattern.sub(REDACTED_TEXT, sanitized)
    return sanitized


def _trim_string(value: str, *, max_string_bytes: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= max_string_bytes:
        return value

    suffix_bytes = _TRUNCATED_SUFFIX.encode("utf-8")
    if max_string_bytes <= len(suffix_bytes):
        return suffix_bytes[:max_string_bytes].decode("utf-8", errors="ignore")

    prefix_budget = max_string_bytes - len(suffix_bytes)
    prefix = encoded[:prefix_budget]
    while True:
        try:
            text = prefix.decode("utf-8")
            break
        except UnicodeDecodeError as exc:
            prefix = prefix[:exc.start]
    return text + _TRUNCATED_SUFFIX


def _safe_key_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (bool, int, float)):
        return str(value)
    return OBJECT_MARKER


def _normalize_key(value: str) -> str:
    normalized = _CAMEL_WORD_BOUNDARY.sub(r"\1_\2", value.strip())
    normalized = _CAMEL_CASE_BOUNDARY.sub(r"\1_\2", normalized)
    return normalized.lower().replace("-", "_").replace(".", "_")


def _is_secret_key(
    normalized_key: str,
    *,
    preserve_secret_references: bool,
) -> bool:
    if not preserve_secret_references and (
        normalized_key == "ref" or normalized_key.endswith("_ref")
    ):
        return True
    if _is_metadata_key(
        normalized_key,
        preserve_secret_references=preserve_secret_references,
    ):
        return False
    parts = tuple(part for part in normalized_key.split("_") if part)
    if parts in _NON_SECRET_KEY_PARTS:
        return False
    for candidate in _SECRET_KEY_PARTS:
        if len(parts) >= len(candidate) and parts[-len(candidate) :] == candidate:
            if parts in _NON_SECRET_KEY_PARTS:
                return False
            return True
    return False


def _is_metadata_key(
    normalized_key: str,
    *,
    preserve_secret_references: bool,
) -> bool:
    if normalized_key in {"configured", "digest"}:
        return True
    if normalized_key == "ref":
        return preserve_secret_references
    if normalized_key.endswith(("_configured", "_digest")):
        return True
    return preserve_secret_references and normalized_key.endswith("_ref")
