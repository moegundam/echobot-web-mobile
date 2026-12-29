from __future__ import annotations

from echobot.orchestration import coordinator
from echobot.orchestration import job_coordinator


def test_coordinator_keeps_job_api_through_a_dedicated_mixin() -> None:
    assert issubclass(
        coordinator.ConversationCoordinator,
        job_coordinator.JobCoordinatorMixin,
    )
    for name in ("get_job", "list_jobs", "retry_job", "cancel_job", "job_counts"):
        assert callable(getattr(coordinator.ConversationCoordinator, name))
