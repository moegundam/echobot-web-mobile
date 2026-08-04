from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path

from echobot.runtime.session_service import SessionLifecycleService
from echobot.runtime.sessions import SessionStore


class _BlockingCoordinator:
    def __init__(self, blocked_session_name: str) -> None:
        self._lock = asyncio.Lock()
        self._blocked_session_name = blocked_session_name
        self._blocked_once = False
        self.restore_started = asyncio.Event()
        self.release_restore = asyncio.Event()
        self.deleted_sessions: set[str] = set()
        self.deletion_generation = 0

    async def session_lock(self, _session_name: str) -> asyncio.Lock:
        return self._lock

    async def cancel_jobs_for_session(self, _session_name: str) -> list[object]:
        return []

    async def mark_session_deleted(self, session_name: str) -> int:
        self.deletion_generation += 1
        self.deleted_sessions.add(session_name)
        return self.deletion_generation

    async def restore_session(
        self,
        session_name: str,
        *,
        expected_deletion_generation: int | None = None,
    ) -> bool:
        if session_name == self._blocked_session_name and not self._blocked_once:
            self._blocked_once = True
            self.restore_started.set()
            await self.release_restore.wait()
        if (
            expected_deletion_generation is not None
            and expected_deletion_generation != self.deletion_generation
        ):
            return False
        self.deleted_sessions.discard(session_name)
        return True

    async def session_deletion_state(self, session_name: str) -> tuple[bool, int]:
        return (
            session_name in self.deleted_sessions,
            self.deletion_generation,
        )


class SessionLifecycleRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_session_target_collision_does_not_rename_primary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary_store = SessionStore(root / "sessions")
            agent_store = SessionStore(root / "agent-sessions")
            primary_store.create_session("old")
            old_agent = agent_store.create_session("old")
            old_agent.history = []
            agent_store.save_session(old_agent)
            new_agent = agent_store.create_session("new")
            new_agent.compressed_summary = "target history must not be mixed"
            agent_store.save_session(new_agent)
            service = SessionLifecycleService(
                primary_store,
                agent_store,
            )

            with self.assertRaisesRegex(ValueError, "already exists: new"):
                await service.rename_session("old", "new")

            self.assertTrue(primary_store.has_session("old"))
            self.assertFalse(primary_store.has_session("new"))
            self.assertTrue(agent_store.has_session("old"))
            self.assertEqual(
                "target history must not be mixed",
                agent_store.load_session("new").compressed_summary,
            )

    async def test_agent_session_partial_rename_rolls_back_both_stores(self) -> None:
        class FailingAgentStore(SessionStore):
            fail_next_rename = False

            def rename_session(self, old_name: str, new_name: str):
                renamed = super().rename_session(old_name, new_name)
                if self.fail_next_rename:
                    self.fail_next_rename = False
                    raise OSError("injected agent rename failure")
                return renamed

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            primary_store = SessionStore(root / "sessions")
            agent_store = FailingAgentStore(root / "agent-sessions")
            primary = primary_store.create_session("old")
            primary.compressed_summary = "primary-canary"
            primary_store.save_session(primary)
            agent = agent_store.create_session("old")
            agent.compressed_summary = "agent-canary"
            agent_store.save_session(agent)
            service = SessionLifecycleService(primary_store, agent_store)
            agent_store.fail_next_rename = True

            with self.assertRaisesRegex(OSError, "agent rename failure"):
                await service.rename_session("old", "new")

            self.assertFalse(primary_store.has_session("new"))
            self.assertFalse(agent_store.has_session("new"))
            self.assertEqual(
                "primary-canary",
                primary_store.load_session("old").compressed_summary,
            )
            self.assertEqual(
                "agent-canary",
                agent_store.load_session("old").compressed_summary,
            )

    async def test_delete_callbacks_run_inside_lifecycle_barrier(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            store.create_session("delete-callback-order")
            store.create_session("replacement")
            store.set_current_session("replacement")
            coordinator = _BlockingCoordinator("unused")
            coordinator.release_restore.set()
            service = SessionLifecycleService(store, coordinator=coordinator)
            events: list[str] = []

            async def before_delete(session_name: str) -> None:
                self.assertEqual("delete-callback-order", session_name)
                self.assertIn(session_name, coordinator.deleted_sessions)
                self.assertTrue(store.has_session(session_name))
                events.append("before")

            async def after_delete(session_name: str) -> None:
                self.assertEqual("delete-callback-order", session_name)
                self.assertIn(session_name, coordinator.deleted_sessions)
                self.assertFalse(store.has_session(session_name))
                events.append("after")

            deleted = await service.delete_session(
                "delete-callback-order",
                before_delete=before_delete,
                after_delete=after_delete,
            )

            self.assertTrue(deleted)
            self.assertEqual(["before", "after"], events)
            self.assertIn("delete-callback-order", coordinator.deleted_sessions)

    async def test_before_delete_failure_restores_session_lifecycle_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            store.create_session("delete-callback-failure")
            coordinator = _BlockingCoordinator("unused")
            coordinator.release_restore.set()
            service = SessionLifecycleService(store, coordinator=coordinator)
            finalized = False

            async def fail_before_delete(session_name: str) -> None:
                self.assertIn(session_name, coordinator.deleted_sessions)
                self.assertTrue(store.has_session(session_name))
                raise RuntimeError("injected cleanup failure")

            async def after_delete(_session_name: str) -> None:
                nonlocal finalized
                finalized = True

            with self.assertRaisesRegex(RuntimeError, "cleanup failure"):
                await service.delete_session(
                    "delete-callback-failure",
                    before_delete=fail_before_delete,
                    after_delete=after_delete,
                )

            self.assertTrue(store.has_session("delete-callback-failure"))
            self.assertNotIn("delete-callback-failure", coordinator.deleted_sessions)
            self.assertFalse(finalized)

    async def test_metadata_update_cannot_revive_renamed_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            store.create_session("metadata-rename-race")
            coordinator = _BlockingCoordinator("metadata-rename-race")
            service = SessionLifecycleService(store, coordinator=coordinator)

            update_task = asyncio.create_task(
                service.update_session_metadata(
                    "metadata-rename-race",
                    lambda metadata: {**metadata, "marker": "updated"},
                ),
            )
            await coordinator.restore_started.wait()
            rename_task = asyncio.create_task(
                service.rename_session(
                    "metadata-rename-race",
                    "metadata-renamed",
                ),
            )
            await asyncio.sleep(0.02)
            coordinator.release_restore.set()
            await asyncio.gather(update_task, rename_task)

            self.assertIn("metadata-rename-race", coordinator.deleted_sessions)
            self.assertFalse(store.has_session("metadata-rename-race"))
            self.assertTrue(store.has_session("metadata-renamed"))

    async def test_metadata_update_cannot_revive_deleted_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            store.create_session("metadata-delete-race")
            coordinator = _BlockingCoordinator("metadata-delete-race")
            service = SessionLifecycleService(store, coordinator=coordinator)

            update_task = asyncio.create_task(
                service.update_session_metadata(
                    "metadata-delete-race",
                    lambda metadata: {**metadata, "marker": "updated"},
                ),
            )
            await coordinator.restore_started.wait()
            delete_task = asyncio.create_task(
                service.delete_session("metadata-delete-race"),
            )
            await asyncio.sleep(0.02)
            coordinator.release_restore.set()
            updated, deleted = await asyncio.gather(update_task, delete_task)

            self.assertEqual("metadata-delete-race", updated.name)
            self.assertTrue(deleted)
            self.assertIn("metadata-delete-race", coordinator.deleted_sessions)
            self.assertFalse(store.has_session("metadata-delete-race"))

    async def test_stale_switch_cannot_revive_deleted_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = SessionStore(Path(temp_dir) / "sessions")
            store.create_session("anchor")
            store.create_session("switch-delete-race")
            coordinator = _BlockingCoordinator("unused")
            coordinator.release_restore.set()
            service = SessionLifecycleService(store, coordinator=coordinator)
            loaded = asyncio.Event()
            release_load = asyncio.Event()
            original_load = service.load_session
            blocked_once = False

            async def blocking_load(name: str):
                nonlocal blocked_once
                session = await original_load(name)
                if name == "switch-delete-race" and not blocked_once:
                    blocked_once = True
                    loaded.set()
                    await release_load.wait()
                return session

            service.load_session = blocking_load  # type: ignore[method-assign]
            switch_task = asyncio.create_task(
                service.switch_session("switch-delete-race"),
            )
            await loaded.wait()
            delete_task = asyncio.create_task(
                service.delete_session("switch-delete-race"),
            )
            await asyncio.sleep(0.02)
            release_load.set()
            switched, deleted = await asyncio.gather(
                switch_task,
                delete_task,
                return_exceptions=True,
            )

            self.assertIsInstance(switched, RuntimeError)
            self.assertTrue(deleted)
            self.assertIn("switch-delete-race", coordinator.deleted_sessions)
            self.assertFalse(store.has_session("switch-delete-race"))
            self.assertNotEqual(
                "switch-delete-race",
                store.get_current_session_name(),
            )


if __name__ == "__main__":
    unittest.main()
