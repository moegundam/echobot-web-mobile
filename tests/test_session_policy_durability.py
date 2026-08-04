from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from echobot.orchestration.coordinator import (
    ConversationCoordinator,
    _pending_user_input_job_policy,
)
from echobot.orchestration.jobs import ConversationJobStore
from echobot.orchestration.turn_runtime import (
    ConversationTurnRuntime,
    apply_session_policy,
)
from echobot.runtime.session_policy import SessionExecutionPolicy


class _PrivateBindableProvider:
    def __init__(self, *, private_network_only: bool = False) -> None:
        self.private_network_only = private_network_only

    def for_private_network_only(self) -> "_PrivateBindableProvider":
        return _PrivateBindableProvider(private_network_only=True)

    @property
    def private_network_enforced(self) -> bool:
        return self.private_network_only


class _NoOpPrivateProvider(_PrivateBindableProvider):
    def for_private_network_only(self) -> "_NoOpPrivateProvider":
        return self


class SessionPolicyDurabilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_job_store_round_trips_an_independent_policy_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "jobs.json"
            store = ConversationJobStore(path)
            snapshot = SessionExecutionPolicy(privacy_mode=True).to_snapshot()

            created = await store.create(
                session_name="private",
                prompt="run",
                immediate_response="",
                role_name="default",
                policy_snapshot=snapshot,
            )
            snapshot["privacy_mode"] = False

            restored = await ConversationJobStore(path).get(created.job_id)

            self.assertIsNotNone(restored)
            self.assertEqual(
                {"version": 1, "privacy_mode": True},
                restored.policy_snapshot if restored else None,
            )

    def test_stricter_policy_rebinds_every_turn_provider(self) -> None:
        provider = _PrivateBindableProvider()
        runtime = ConversationTurnRuntime(
            agent_provider=provider,
            decision_provider=provider,
            roleplay_provider=provider,
        )

        effective = apply_session_policy(
            runtime,
            SessionExecutionPolicy(privacy_mode=True),
        )

        self.assertTrue(effective.policy.privacy_mode)
        for bound_provider in (
            effective.agent_provider,
            effective.decision_provider,
            effective.roleplay_provider,
        ):
            self.assertTrue(bound_provider.private_network_only)

    def test_private_provider_capability_must_confirm_enforcement(self) -> None:
        runtime = ConversationTurnRuntime(agent_provider=_NoOpPrivateProvider())

        with self.assertRaisesRegex(RuntimeError, "confirm private-network"):
            apply_session_policy(
                runtime,
                SessionExecutionPolicy(privacy_mode=True),
            )

    async def test_retry_cannot_relax_the_saved_job_policy(self) -> None:
        store = ConversationJobStore()
        job = await store.create(
            session_name="private",
            prompt="retry me",
            immediate_response="",
            role_name="default",
            policy_snapshot=SessionExecutionPolicy(
                privacy_mode=True,
            ).to_snapshot(),
        )
        await store.set_failed(job.job_id, final_response="failed", error="failed")
        coordinator = object.__new__(ConversationCoordinator)
        coordinator._jobs = store
        expected_result = object()
        coordinator.handle_user_turn = AsyncMock(return_value=expected_result)

        result = await coordinator.retry_job(job.job_id)

        self.assertIs(expected_result, result)
        minimum_policy = coordinator.handle_user_turn.await_args.kwargs[
            "minimum_policy"
        ]
        self.assertTrue(minimum_policy.privacy_mode)

    async def test_retry_of_legacy_job_without_snapshot_fails_closed(self) -> None:
        store = ConversationJobStore()
        job = await store.create(
            session_name="legacy",
            prompt="retry me",
            immediate_response="",
            role_name="default",
            policy_snapshot=None,
        )
        await store.set_failed(job.job_id, final_response="failed", error="failed")
        coordinator = object.__new__(ConversationCoordinator)
        coordinator._jobs = store
        coordinator.handle_user_turn = AsyncMock(return_value=object())

        await coordinator.retry_job(job.job_id)

        minimum_policy = coordinator.handle_user_turn.await_args.kwargs[
            "minimum_policy"
        ]
        self.assertTrue(minimum_policy.privacy_mode)

    async def test_pending_input_uses_the_exact_originating_job_policy(self) -> None:
        store = ConversationJobStore()
        private_job = await store.create(
            session_name="demo",
            prompt="private request",
            immediate_response="",
            role_name="default",
            policy_snapshot=SessionExecutionPolicy(
                privacy_mode=True,
            ).to_snapshot(),
        )
        public_job = await store.create(
            session_name="demo",
            prompt="public request",
            immediate_response="",
            role_name="default",
            policy_snapshot=SessionExecutionPolicy().to_snapshot(),
        )
        await store.set_waiting_for_input(
            private_job.job_id,
            final_response="waiting",
            pending_user_input={"prompt": "private follow-up"},
        )
        await store.set_waiting_for_input(
            public_job.job_id,
            final_response="waiting",
            pending_user_input={"prompt": "public follow-up"},
        )

        policy = await _pending_user_input_job_policy(
            store,
            "demo",
            {"prompt": "private follow-up", "job_id": private_job.job_id},
        )

        self.assertTrue(policy.privacy_mode)

    async def test_pending_input_with_missing_origin_job_fails_closed(self) -> None:
        policy = await _pending_user_input_job_policy(
            ConversationJobStore(),
            "demo",
            {"prompt": "follow-up", "job_id": "missing"},
        )

        self.assertTrue(policy.privacy_mode)


if __name__ == "__main__":
    unittest.main()
