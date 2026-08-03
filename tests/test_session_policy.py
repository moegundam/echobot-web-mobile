from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from echobot.app.schemas import UpdateSessionRuntimeOverridesRequest
from echobot.app.services.session_runtime_overrides import SessionRuntimeOverrideService
from echobot.runtime.session_policy import SessionExecutionPolicy


class SessionExecutionPolicyTests(unittest.TestCase):
    def test_privacy_mode_is_session_scoped_and_fail_closed(self) -> None:
        service = SessionRuntimeOverrideService()

        service.set_override("private", {"privacy_mode": True})

        self.assertTrue(service.get_override("private")["privacy_mode"])
        self.assertEqual({}, service.get_override("other"))
        with self.assertRaises(ValueError):
            service.set_override("private", {"privacy_mode": "true"})

    def test_policy_snapshot_round_trip_and_strictest_merge(self) -> None:
        configured = SessionExecutionPolicy()
        private = SessionExecutionPolicy(privacy_mode=True)

        restored = SessionExecutionPolicy.from_snapshot(private.to_snapshot())

        self.assertEqual(private, restored)
        self.assertEqual(private, configured.strictest(private))
        self.assertEqual(private, private.strictest(configured))
        self.assertEqual(private.revision, restored.revision)
        self.assertNotEqual(configured.revision, private.revision)

    def test_missing_or_invalid_durable_snapshot_fails_closed(self) -> None:
        self.assertTrue(
            SessionExecutionPolicy.from_snapshot(None, fail_closed=True).privacy_mode
        )
        self.assertTrue(
            SessionExecutionPolicy.from_snapshot(
                {"version": 999, "privacy_mode": False},
                fail_closed=True,
            ).privacy_mode
        )

    def test_runtime_override_schema_requires_a_real_boolean(self) -> None:
        request = UpdateSessionRuntimeOverridesRequest(privacy_mode=True)
        self.assertTrue(request.privacy_mode)

        with self.assertRaises(ValidationError):
            UpdateSessionRuntimeOverridesRequest.model_validate(
                {"privacy_mode": "true"}
            )

    def test_privacy_policy_survives_service_restart_without_persisting_ui_overrides(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            policy_path = Path(temp_dir) / "session-runtime" / "policies.json"
            first = SessionRuntimeOverrideService(policy_path=policy_path)
            first.set_override(
                "private",
                {
                    "privacy_mode": True,
                    "model_profile_id": "temporary-model",
                },
            )

            restored = SessionRuntimeOverrideService(policy_path=policy_path)

            self.assertEqual(
                {"privacy_mode": True},
                restored.get_override("private"),
            )
            self.assertEqual(0o600, policy_path.stat().st_mode & 0o777)

    def test_corrupt_policy_store_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            policy_path = Path(temp_dir) / "session-runtime" / "policies.json"
            policy_path.parent.mkdir(parents=True)
            policy_path.write_text(
                json.dumps({"version": 999, "sessions": {}}),
                encoding="utf-8",
            )

            restored = SessionRuntimeOverrideService(policy_path=policy_path)

            self.assertTrue(restored.get_override("any-session")["privacy_mode"])

    def test_policy_rename_and_delete_follow_session_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            policy_path = Path(temp_dir) / "session-runtime" / "policies.json"
            service = SessionRuntimeOverrideService(policy_path=policy_path)
            service.set_override(
                "old",
                {"privacy_mode": True, "model_profile_id": "temporary"},
            )

            service.rename_override("old", "new")
            restored = SessionRuntimeOverrideService(policy_path=policy_path)

            self.assertNotIn("privacy_mode", restored.get_override("old"))
            self.assertTrue(restored.get_override("new")["privacy_mode"])
            self.assertEqual(
                "temporary",
                service.get_override("new")["model_profile_id"],
            )

            restored.clear_override("new")
            recreated = SessionRuntimeOverrideService(policy_path=policy_path)
            self.assertNotIn("privacy_mode", recreated.get_override("new"))


if __name__ == "__main__":
    unittest.main()
