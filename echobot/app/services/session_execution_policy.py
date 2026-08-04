from __future__ import annotations

import asyncio

from ...session_policy import SessionExecutionPolicy
from ...runtime.sessions import normalize_session_name


class SessionExecutionPolicyResolutionError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def resolve_session_execution_policy(
    runtime,
    session_name: str | None,
) -> tuple[str, SessionExecutionPolicy]:
    """Resolve and validate the durable policy for one existing Session."""
    session_service = getattr(runtime, "session_service", None)
    if session_service is None:
        raise SessionExecutionPolicyResolutionError(
            503,
            "Session service is not ready",
        )

    try:
        if session_name is None or not str(session_name).strip():
            current_session = await session_service.load_current_session()
            normalized_name = current_session.name
        else:
            normalized_name = normalize_session_name(session_name)
    except ValueError as exc:
        raise SessionExecutionPolicyResolutionError(404, str(exc)) from exc

    override_service = getattr(runtime, "session_runtime_override_service", None)
    if override_service is None:
        policy = SessionExecutionPolicy(privacy_mode=True)
    else:
        policy = await asyncio.to_thread(
            override_service.get_policy,
            normalized_name,
        )

    # Validate after reading policy so a concurrent delete cannot relax an
    # already-started request before the provider gate runs.
    try:
        session = await session_service.load_session(normalized_name)
    except ValueError as exc:
        raise SessionExecutionPolicyResolutionError(404, str(exc)) from exc
    return session.name, policy


async def resolve_session_lifecycle_generation(
    runtime,
    session_name: str,
) -> int:
    """Return the active lifecycle generation for one Session name."""
    normalized_name = normalize_session_name(session_name)
    context = getattr(runtime, "context", None)
    coordinator = getattr(context, "coordinator", None)
    state_reader = getattr(coordinator, "session_deletion_state", None)
    if state_reader is None:
        raise SessionExecutionPolicyResolutionError(
            503,
            "Session lifecycle state is not ready",
        )
    try:
        deleted, generation = await state_reader(normalized_name)
    except Exception as exc:
        raise SessionExecutionPolicyResolutionError(
            503,
            "Session lifecycle state is unavailable",
        ) from exc
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 0
    ):
        raise SessionExecutionPolicyResolutionError(
            503,
            "Session lifecycle state is invalid",
        )
    if deleted:
        raise SessionExecutionPolicyResolutionError(
            404,
            f"Session is deleted: {normalized_name}",
        )
    return generation


__all__ = [
    "SessionExecutionPolicyResolutionError",
    "resolve_session_execution_policy",
    "resolve_session_lifecycle_generation",
]
