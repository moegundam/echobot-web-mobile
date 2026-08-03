from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeAlias


JsonValue: TypeAlias = (
    str | int | float | bool | None | list[Any] | dict[str, Any]
)
MAX_RUN_FIELD_BYTES = 64 * 1024
MAX_RUN_STEPS = 128
MAX_NAME_LENGTH = 128

RUN_RESUMABLE_STATUSES = frozenset(
    {"pending", "running", "failed", "interrupted", "waiting_for_approval"}
)
NON_SIDE_EFFECT_KINDS = frozenset(
    {"checkpoint", "decision", "model", "read", "roleplay"}
)
SENSITIVE_KEY_PARTS = frozenset(
    {
        "api_key",
        "authorization",
        "cookie",
        "password",
        "prompt",
        "raw_prompt",
        "secret",
        "token",
    }
)
SAFE_SENSITIVE_SUFFIXES = (
    "_configured",
    "_digest",
    "_ref",
    "_sha256",
)


@dataclass(slots=True, frozen=True)
class RunStepDefinition:
    step_id: str
    kind: str
    payload: dict[str, JsonValue] = field(default_factory=dict)
    idempotency_key: str = ""
    requires_approval: bool = False
    approval_id: str = ""
    side_effect: bool | None = None


@dataclass(slots=True)
class DurableRunStep:
    step_id: str
    kind: str
    payload: dict[str, JsonValue]
    envelope_digest: str
    idempotency_key: str
    requires_approval: bool
    approval_id: str
    side_effect: bool
    status: str = "pending"
    effect_state: str = "none"
    attempts: int = 0
    result: JsonValue = None
    error: str = ""
    started_at: str = ""
    finished_at: str = ""
    updated_at: str = ""
    replayed: bool = False
    reconciled: bool = False


@dataclass(slots=True)
class DurableAgentRun:
    run_id: str
    owner_user_id: str
    session_name: str
    status: str
    steps: list[DurableRunStep]
    metadata: dict[str, JsonValue]
    checkpoint: dict[str, JsonValue]
    idempotency_results: dict[str, JsonValue]
    current_step_id: str
    created_at: str
    updated_at: str
    started_at: str = ""
    finished_at: str = ""
    error: str = ""
    resume_count: int = 0
    revision: int = 1


class DurableRunIntegrityError(ValueError):
    """Raised when immutable persisted run data fails its digest check."""


class DurableRunLeaseConflict(RuntimeError):
    """Raised when another executor currently owns the run lease."""


class DurableRunReconciliationRequired(ValueError):
    """Raised when an uncertain side effect must be reconciled explicitly."""


def build_steps(definitions: list[RunStepDefinition]) -> list[DurableRunStep]:
    if not definitions:
        raise ValueError("At least one run step is required")
    if len(definitions) > MAX_RUN_STEPS:
        raise ValueError(f"A run may contain at most {MAX_RUN_STEPS} steps")

    result: list[DurableRunStep] = []
    seen_ids: set[str] = set()
    seen_idempotency_keys: set[str] = set()
    for definition in definitions:
        step_id = normalize_name(definition.step_id, field_name="step_id")
        kind = normalize_name(definition.kind, field_name="kind")
        if step_id in seen_ids:
            raise ValueError(f"Duplicate step id: {step_id}")
        seen_ids.add(step_id)

        idempotency_key = normalize_optional_name(
            definition.idempotency_key,
            field_name="idempotency_key",
        )
        if idempotency_key:
            if idempotency_key in seen_idempotency_keys:
                raise ValueError(
                    f"Duplicate idempotency key: {idempotency_key}"
                )
            seen_idempotency_keys.add(idempotency_key)

        payload = bounded_safe_mapping(
            definition.payload,
            field_name=f"step {step_id} payload",
        )
        approval_id = normalize_optional_name(
            definition.approval_id,
            field_name="approval_id",
        )
        side_effect = (
            kind not in NON_SIDE_EFFECT_KINDS
            if definition.side_effect is None
            else bool(definition.side_effect)
        )
        envelope = step_envelope(
            step_id=step_id,
            kind=kind,
            payload=payload,
            idempotency_key=idempotency_key,
            requires_approval=bool(definition.requires_approval),
            approval_id=approval_id,
            side_effect=side_effect,
        )
        result.append(
            DurableRunStep(
                step_id=step_id,
                kind=kind,
                payload=payload,
                envelope_digest=value_sha256(envelope),
                idempotency_key=idempotency_key,
                requires_approval=bool(definition.requires_approval),
                approval_id=approval_id,
                side_effect=side_effect,
            )
        )
    return result


def validate_run_integrity(run: DurableAgentRun) -> None:
    seen_ids: set[str] = set()
    seen_idempotency_keys: set[str] = set()
    for step in run.steps:
        if step.step_id in seen_ids:
            raise DurableRunIntegrityError(
                f"duplicate persisted step id: {step.step_id}"
            )
        seen_ids.add(step.step_id)
        if step.idempotency_key:
            if step.idempotency_key in seen_idempotency_keys:
                raise DurableRunIntegrityError(
                    "duplicate persisted idempotency key: "
                    f"{step.idempotency_key}"
                )
            seen_idempotency_keys.add(step.idempotency_key)
        expected = value_sha256(
            step_envelope(
                step_id=step.step_id,
                kind=step.kind,
                payload=step.payload,
                idempotency_key=step.idempotency_key,
                requires_approval=step.requires_approval,
                approval_id=step.approval_id,
                side_effect=step.side_effect,
            )
        )
        if not step.envelope_digest or step.envelope_digest != expected:
            raise DurableRunIntegrityError(
                f"step envelope digest check failed for step: {step.step_id}"
            )


def step_envelope(
    *,
    step_id: str,
    kind: str,
    payload: dict[str, JsonValue],
    idempotency_key: str,
    requires_approval: bool,
    approval_id: str,
    side_effect: bool,
) -> dict[str, JsonValue]:
    return {
        "step_id": step_id,
        "kind": kind,
        "payload": payload,
        "idempotency_key": idempotency_key,
        "requires_approval": requires_approval,
        "approval_id": approval_id,
        "side_effect": side_effect,
    }


def require_step(run: DurableAgentRun, step_id: str) -> DurableRunStep:
    normalized_id = str(step_id or "").strip()
    for step in run.steps:
        if step.step_id == normalized_id:
            return step
    raise ValueError(f"Run step not found: {normalized_id}")


def copy_run(run: DurableAgentRun) -> DurableAgentRun:
    return deepcopy(run)


def bounded_safe_mapping(
    value: dict[str, JsonValue],
    *,
    field_name: str,
) -> dict[str, JsonValue]:
    normalized = bounded_mapping(value, field_name=field_name)
    _reject_sensitive_keys(normalized, field_name=field_name)
    return normalized


def bounded_mapping(
    value: dict[str, JsonValue],
    *,
    field_name: str,
) -> dict[str, JsonValue]:
    normalized = bounded_value(value, field_name=field_name)
    if not isinstance(normalized, dict):
        raise ValueError(f"{field_name} must be an object")
    return normalized


def bounded_value(value: JsonValue, *, field_name: str) -> JsonValue:
    try:
        serialized = canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be JSON serializable") from exc
    if len(serialized.encode("utf-8")) > MAX_RUN_FIELD_BYTES:
        raise ValueError(f"{field_name} exceeds {MAX_RUN_FIELD_BYTES} bytes")
    return deepcopy(value)


def canonical_json(value: JsonValue) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def value_sha256(value: JsonValue) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def normalize_name(value: str, *, field_name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{field_name} is required")
    if len(normalized) > MAX_NAME_LENGTH:
        raise ValueError(
            f"{field_name} must be at most {MAX_NAME_LENGTH} characters"
        )
    return normalized


def normalize_optional_name(value: object, *, field_name: str) -> str:
    normalized = str(value or "").strip()
    if len(normalized) > MAX_NAME_LENGTH:
        raise ValueError(
            f"{field_name} must be at most {MAX_NAME_LENGTH} characters"
        )
    return normalized


def now_text() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _reject_sensitive_keys(value: JsonValue, *, field_name: str) -> None:
    if isinstance(value, list):
        for item in value:
            _reject_sensitive_keys(item, field_name=field_name)
        return
    if not isinstance(value, dict):
        return
    for raw_key, item in value.items():
        key = str(raw_key).strip().lower().replace("-", "_")
        if not key.endswith(SAFE_SENSITIVE_SUFFIXES):
            segments = set(key.split("_"))
            contains_sensitive_part = any(
                key == part
                or key.startswith(f"{part}_")
                or key.endswith(f"_{part}")
                for part in SENSITIVE_KEY_PARTS
            )
            if contains_sensitive_part or segments & SENSITIVE_KEY_PARTS:
                raise ValueError(
                    f"{field_name} contains prohibited sensitive key: {raw_key}"
                )
        _reject_sensitive_keys(item, field_name=field_name)


__all__ = [
    "DurableAgentRun",
    "DurableRunIntegrityError",
    "DurableRunLeaseConflict",
    "DurableRunReconciliationRequired",
    "DurableRunStep",
    "JsonValue",
    "RUN_RESUMABLE_STATUSES",
    "RunStepDefinition",
    "bounded_mapping",
    "bounded_safe_mapping",
    "bounded_value",
    "build_steps",
    "copy_run",
    "normalize_name",
    "now_text",
    "require_step",
    "validate_run_integrity",
]
