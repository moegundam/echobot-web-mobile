from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..channels import OutboundMessage
from ..session_policy import SessionExecutionPolicy


EGRESS_SESSION_METADATA_KEY = "echobot_policy_session_name"
EGRESS_SCOPE_METADATA_KEY = "echobot_policy_scope_id"
EGRESS_SNAPSHOT_METADATA_KEY = "echobot_policy_snapshot"
EGRESS_LIFECYCLE_GENERATION_KEY = "echobot_session_lifecycle_generation"

SessionPolicyResolver = Callable[[str], Awaitable[SessionExecutionPolicy]]
ScopedSessionPolicyResolver = Callable[
    [str, str],
    Awaitable[SessionExecutionPolicy],
]
SessionLifecycleResolver = Callable[[str], Awaitable[int | None]]
ScopedSessionLifecycleResolver = Callable[
    [str, str],
    Awaitable[int | None],
]


def stamp_outbound_policy(
    outbound: OutboundMessage,
    *,
    session_name: str,
    scope_id: str,
    policy: SessionExecutionPolicy,
    lifecycle_generation: int,
) -> None:
    outbound.delivery_policy = {
        EGRESS_SESSION_METADATA_KEY: session_name,
        EGRESS_SCOPE_METADATA_KEY: scope_id,
        EGRESS_SNAPSHOT_METADATA_KEY: policy.to_snapshot(),
        EGRESS_LIFECYCLE_GENERATION_KEY: lifecycle_generation,
    }


async def outbound_policy_allows_delivery(
    outbound: OutboundMessage,
    *,
    shared_resolver: SessionPolicyResolver,
    shared_lifecycle_resolver: SessionLifecycleResolver,
    scoped_resolver: ScopedSessionPolicyResolver | None = None,
    scoped_lifecycle_resolver: ScopedSessionLifecycleResolver | None = None,
) -> bool:
    try:
        session_name = str(
            outbound.delivery_policy.get(EGRESS_SESSION_METADATA_KEY) or "",
        ).strip()
        scope_id = str(
            outbound.delivery_policy.get(EGRESS_SCOPE_METADATA_KEY) or "",
        ).strip()
        if not session_name:
            return False
        minimum_policy = SessionExecutionPolicy.from_snapshot(
            outbound.delivery_policy.get(EGRESS_SNAPSHOT_METADATA_KEY),
            fail_closed=True,
        )
        queued_generation = outbound.delivery_policy.get(
            EGRESS_LIFECYCLE_GENERATION_KEY,
        )
        if (
            isinstance(queued_generation, bool)
            or not isinstance(queued_generation, int)
            or queued_generation < 0
        ):
            return False
        if scope_id:
            if scoped_resolver is None or scoped_lifecycle_resolver is None:
                return False
            current_policy = await scoped_resolver(scope_id, session_name)
            current_generation = await scoped_lifecycle_resolver(
                scope_id,
                session_name,
            )
        else:
            current_policy = await shared_resolver(session_name)
            current_generation = await shared_lifecycle_resolver(session_name)
        if current_generation != queued_generation:
            return False
        return not current_policy.strictest(minimum_policy).privacy_mode
    except Exception:
        return False


__all__ = [
    "EGRESS_LIFECYCLE_GENERATION_KEY",
    "EGRESS_SCOPE_METADATA_KEY",
    "EGRESS_SESSION_METADATA_KEY",
    "EGRESS_SNAPSHOT_METADATA_KEY",
    "outbound_policy_allows_delivery",
    "stamp_outbound_policy",
]
