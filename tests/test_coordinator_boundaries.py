from __future__ import annotations

import asyncio

from echobot.orchestration import coordinator
from echobot.orchestration import approval_coordinator
from echobot.orchestration import conversation_state
from echobot.orchestration import session_coordinator
from echobot.orchestration.jobs import ConversationJobStore
from echobot.orchestration.turn_runtime import SessionExecutionPolicy


def test_coordinator_reexports_continuation_helpers_for_existing_patch_points() -> None:
    assert (
        coordinator._build_agent_handoff_text
        is conversation_state.build_agent_handoff_text
    )
    assert (
        coordinator._pending_user_input_from_metadata
        is conversation_state.pending_user_input_from_metadata
    )
    assert (
        coordinator._pending_user_input_job_policy
        is conversation_state.pending_user_input_job_policy
    )
    assert issubclass(
        coordinator.ConversationCoordinator,
        approval_coordinator.ApprovalCoordinatorMixin,
    )
    assert issubclass(
        coordinator.ConversationCoordinator,
        session_coordinator.SessionCoordinatorMixin,
    )


def test_pending_input_policy_remains_fail_closed_at_the_module_boundary() -> None:
    policy = asyncio.run(
        conversation_state.pending_user_input_job_policy(
            ConversationJobStore(),
            "missing-session",
            {"job_id": "missing-job", "prompt": "Need a decision"},
        )
    )

    assert policy == SessionExecutionPolicy(privacy_mode=True)
