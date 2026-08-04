from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from echobot.app.services.session_application import SessionApplicationService
from echobot.app.services.roles import RoleMutationRollbackError, RoleService
from echobot.concurrency import AsyncReentrantLock
from echobot.orchestration import RoleCard, RoleCardRegistry
from echobot.orchestration import role_name_from_metadata, set_role_name
from echobot.orchestration.roles import DEFAULT_ROLE_PROMPT
from echobot.runtime.session_service import SessionLifecycleService
from echobot.runtime.sessions import ChatSession, SessionStore


class RoleCardRegistryTests(unittest.TestCase):
    def test_discover_creates_default_role_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)

            registry = RoleCardRegistry.discover(project_root=workspace)

            default_path = workspace / ".echobot" / "roles" / "default.md"
            self.assertTrue(default_path.exists())
            self.assertEqual(DEFAULT_ROLE_PROMPT, default_path.read_text(encoding="utf-8").strip())
            self.assertEqual(DEFAULT_ROLE_PROMPT, registry.require("default").prompt)

    def test_discover_uses_existing_workspace_default_role_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            default_path = workspace / ".echobot" / "roles" / "default.md"
            default_path.parent.mkdir(parents=True, exist_ok=True)
            default_path.write_text("# Default Role\n\n这是自定义默认角色。", encoding="utf-8")

            registry = RoleCardRegistry.discover(project_root=workspace)

            self.assertEqual(
                "# Default Role\n\n这是自定义默认角色。",
                registry.require(None).prompt,
            )

    def test_workspace_default_role_has_highest_priority(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            project_roles = workspace / "roles"
            workspace_roles = workspace / ".echobot" / "roles"
            project_roles.mkdir(parents=True, exist_ok=True)
            workspace_roles.mkdir(parents=True, exist_ok=True)
            (project_roles / "default.md").write_text(
                "# Default Role\n\n这是 project roles 里的默认角色。",
                encoding="utf-8",
            )
            (workspace_roles / "default.md").write_text(
                "# Default Role\n\n这是 .echobot roles 里的默认角色。",
                encoding="utf-8",
            )

            registry = RoleCardRegistry.discover(project_root=workspace)

            self.assertEqual(
                "# Default Role\n\n这是 .echobot roles 里的默认角色。",
                registry.require("default").prompt,
            )


class RoleServiceRenameTransactionTests(unittest.IsolatedAsyncioTestCase):
    async def test_rename_rollback_error_preserves_both_failure_causes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Old Role", "Original prompt")
            original_error = OSError("original delete failure")
            rollback_error = OSError("rollback restore failure")

            def fail_delete(_role_name: str) -> bool:
                raise original_error

            def fail_restore(**_kwargs) -> None:
                raise rollback_error

            service._delete_role_files_sync = fail_delete  # type: ignore[method-assign]
            service._restore_role_files_sync = fail_restore  # type: ignore[method-assign]

            with self.assertRaises(RoleMutationRollbackError) as raised:
                await service.rename_role("Old Role", "New Role")

            self.assertIs(original_error, raised.exception.original_error)
            self.assertEqual((rollback_error,), raised.exception.rollback_errors)
            self.assertIsInstance(raised.exception.__cause__, BaseExceptionGroup)
            self.assertIn(rollback_error, raised.exception.__cause__.exceptions)

    async def test_mutation_recovery_restores_role_when_old_and_new_files_exist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Old Role", "Original prompt")
            await service.create_role("New Role", "Partial prompt")
            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "new-role")
            session_store.save_session(session)

            restored = await service.restore_character_mutation(
                RoleCard(name="old-role", prompt="Original prompt"),
                "new-role",
            )

            self.assertEqual("old-role", restored.name)
            self.assertEqual("Original prompt", restored.prompt)
            self.assertIsNone(registry.get("new-role"))
            self.assertEqual(
                "old-role",
                role_name_from_metadata(session_store.load_session("demo").metadata),
            )

    async def test_create_restores_file_when_registry_reload_fails_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            original_reload = registry.reload
            calls = 0

            def fail_once() -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("injected role reload failure")
                original_reload()

            registry.reload = fail_once  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "role reload failure"):
                await service.create_role("Host", "New prompt")

            self.assertIsNone(registry.get("host"))
            self.assertFalse((workspace / ".echobot" / "roles" / "host.md").exists())

    async def test_update_restores_previous_file_when_reload_fails_after_write(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Host", "Original prompt")
            original_reload = registry.reload
            calls = 0

            def fail_once() -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("injected role reload failure")
                original_reload()

            registry.reload = fail_once  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "role reload failure"):
                await service.update_role("Host", "Changed prompt")

            self.assertEqual("Original prompt", registry.require("host").prompt)
            self.assertEqual(
                "Original prompt",
                (workspace / ".echobot" / "roles" / "host.md")
                .read_text(encoding="utf-8")
                .strip(),
            )

    async def test_rename_rolls_back_role_file_and_sessions_when_session_save_fails(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Old Role", "Old prompt")

            first = session_store.create_session("first")
            first.metadata = set_role_name(first.metadata, "old-role")
            session_store.save_session(first)
            second = session_store.create_session("second")
            second.metadata = set_role_name(second.metadata, "old-role")
            session_store.save_session(second)
            unrelated = session_store.create_session("unrelated")
            unrelated.metadata = set_role_name(unrelated.metadata, "default")
            session_store.save_session(unrelated)

            original_save_session = session_store.save_session
            renamed_save_count = 0

            def save_with_injected_failure(session: ChatSession) -> None:
                nonlocal renamed_save_count
                if role_name_from_metadata(session.metadata) == "new-role":
                    renamed_save_count += 1
                    if renamed_save_count == 2:
                        raise RuntimeError("injected session save failure")
                original_save_session(session)

            session_store.save_session = save_with_injected_failure  # type: ignore[method-assign]

            with self.assertRaisesRegex(RuntimeError, "injected session save failure"):
                await service.rename_role("Old Role", "New Role", prompt="New prompt")

            self.assertIsNotNone(registry.get("old-role"))
            self.assertIsNone(registry.get("new-role"))
            self.assertTrue((workspace / ".echobot" / "roles" / "old-role.md").exists())
            self.assertFalse((workspace / ".echobot" / "roles" / "new-role.md").exists())
            self.assertEqual(
                "old-role",
                role_name_from_metadata(session_store.load_session("first").metadata),
            )
            self.assertEqual(
                "old-role",
                role_name_from_metadata(session_store.load_session("second").metadata),
            )
            self.assertEqual(
                "default",
                role_name_from_metadata(session_store.load_session("unrelated").metadata),
            )

    async def test_rename_rolls_back_sessions_and_new_role_file_when_old_delete_fails(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(
                registry,
                session_store,
                service_type=_DeleteFailingRoleService,
            )
            await service.create_role("Old Role", "Old prompt")

            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "old-role")
            session_store.save_session(session)

            with self.assertRaisesRegex(RuntimeError, "injected role delete failure"):
                await service.rename_role("Old Role", "New Role", prompt="New prompt")

            self.assertIsNotNone(registry.get("old-role"))
            self.assertIsNone(registry.get("new-role"))
            self.assertTrue((workspace / ".echobot" / "roles" / "old-role.md").exists())
            self.assertFalse((workspace / ".echobot" / "roles" / "new-role.md").exists())
            self.assertEqual(
                "old-role",
                role_name_from_metadata(session_store.load_session("demo").metadata),
            )

    async def test_rename_updates_role_file_and_all_matching_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Old Role", "Old prompt")

            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "old-role")
            session_store.save_session(session)

            renamed = await service.rename_role(
                " Old Role ",
                " New Role ",
                prompt="  New prompt  ",
            )

            self.assertEqual("new-role", renamed.name)
            self.assertEqual("New prompt", renamed.prompt)
            self.assertIsNone(registry.get("old-role"))
            self.assertEqual(
                "new-role",
                role_name_from_metadata(session_store.load_session("demo").metadata),
            )

    async def test_delete_rolls_back_role_and_session_metadata_when_save_fails(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Host", "Host prompt")
            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "host")
            session_store.save_session(session)

            original_save = session_store.save_session

            def fail_default_role_save(next_session: ChatSession) -> None:
                if role_name_from_metadata(next_session.metadata) == "default":
                    raise OSError("injected role reset failure")
                original_save(next_session)

            session_store.save_session = fail_default_role_save  # type: ignore[method-assign]

            with self.assertRaisesRegex(OSError, "role reset failure"):
                await service.delete_role("host")

            self.assertIsNotNone(registry.get("host"))
            self.assertTrue((workspace / ".echobot" / "roles" / "host.md").exists())
            self.assertEqual(
                "host",
                role_name_from_metadata(session_store.load_session("demo").metadata),
            )

    async def test_delete_resets_session_binding_before_removing_role_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, _lifecycle = _role_service(registry, session_store)
            await service.create_role("Host", "Host prompt")
            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "host")
            session_store.save_session(session)
            events: list[str] = []
            original_save = session_store.save_session
            original_delete = service._delete_role_files_sync

            def tracked_save(next_session: ChatSession) -> None:
                if role_name_from_metadata(next_session.metadata) == "default":
                    events.append("session-reset")
                original_save(next_session)

            def tracked_delete(role_name: str) -> bool:
                events.append("role-file-delete")
                return original_delete(role_name)

            session_store.save_session = tracked_save  # type: ignore[method-assign]
            service._delete_role_files_sync = tracked_delete  # type: ignore[method-assign]

            await service.delete_role("host")

            self.assertEqual(["session-reset", "role-file-delete"], events)

    async def test_character_rename_cannot_resurrect_concurrently_deleted_session(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            service, lifecycle = _role_service(registry, session_store)
            await service.create_role("Old Role", "Old prompt")
            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "old-role")
            session.compressed_summary = "DELETED-HISTORY-CANARY"
            session_store.save_session(session)

            save_started = threading.Event()
            release_save = threading.Event()
            original_save = session_store.save_session
            blocked_once = False

            def blocking_save(next_session: ChatSession) -> None:
                nonlocal blocked_once
                if (
                    not blocked_once
                    and role_name_from_metadata(next_session.metadata) == "new-role"
                ):
                    blocked_once = True
                    save_started.set()
                    if not release_save.wait(timeout=2):
                        raise TimeoutError("test did not release Session save")
                original_save(next_session)

            session_store.save_session = blocking_save  # type: ignore[method-assign]
            rename_task = asyncio.create_task(
                service.rename_role("Old Role", "New Role"),
            )
            self.assertTrue(
                await asyncio.to_thread(save_started.wait, 2),
                "rename did not reach Session save",
            )
            delete_task = asyncio.create_task(lifecycle.delete_session("demo"))
            await asyncio.sleep(0.02)
            release_save.set()
            renamed, deleted = await asyncio.gather(rename_task, delete_task)

            self.assertEqual("new-role", renamed.name)
            self.assertTrue(deleted)
            self.assertFalse(session_store.has_session("demo"))

    async def test_character_delete_waits_for_session_binding_transaction(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            binding_lock = asyncio.Lock()
            service, _lifecycle = _role_service(
                registry,
                session_store,
                binding_lock=binding_lock,
            )
            await service.create_role("Host", "Host prompt")

            await binding_lock.acquire()
            delete_task = asyncio.create_task(service.delete_role("host"))
            try:
                await asyncio.sleep(0)
                self.assertFalse(delete_task.done())
                session = session_store.create_session("demo")
                session.metadata = set_role_name(session.metadata, "host")
                session_store.save_session(session)
            finally:
                binding_lock.release()

            self.assertEqual("host", await delete_task)
            self.assertIsNone(registry.get("host"))
            self.assertEqual(
                "default",
                role_name_from_metadata(session_store.load_session("demo").metadata),
            )

    async def test_session_rename_cannot_escape_character_delete_binding_barrier(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            registry = RoleCardRegistry.discover(project_root=workspace)
            session_store = SessionStore(workspace / ".echobot" / "sessions")
            binding_lock = AsyncReentrantLock()
            role_service, lifecycle = _role_service(
                registry,
                session_store,
                binding_lock=binding_lock,
            )
            await role_service.create_role("Host", "Host prompt")
            session = session_store.create_session("demo")
            session.metadata = set_role_name(session.metadata, "host")
            session_store.save_session(session)
            rename_started = asyncio.Event()
            release_rename = asyncio.Event()

            async def rename_memory(_old_name, _new_name, **_kwargs):
                rename_started.set()
                await release_rename.wait()

            runtime = SimpleNamespace(
                session_binding_lock=binding_lock,
                session_service=lifecycle,
                session_runtime_override_service=SimpleNamespace(
                    rename_override=lambda _old, _new: None,
                    flush_policies=lambda: None,
                ),
                context=SimpleNamespace(
                    owner_user_id="owner-a",
                    memory_support=SimpleNamespace(rename_session=rename_memory),
                ),
            )

            with patch(
                "echobot.app.services.session_application.notify_session_runtime_context_changed",
                new=AsyncMock(),
            ):
                rename_task = asyncio.create_task(
                    SessionApplicationService(runtime).rename_session("demo", "renamed"),
                )
                await rename_started.wait()
                delete_task = asyncio.create_task(role_service.delete_role("host"))
                await asyncio.sleep(0)
                self.assertFalse(delete_task.done())
                release_rename.set()
                renamed, deleted = await asyncio.gather(rename_task, delete_task)

            self.assertEqual("renamed", renamed.name)
            self.assertEqual("host", deleted)
            self.assertEqual(
                "default",
                role_name_from_metadata(session_store.load_session("renamed").metadata),
            )


class _DeleteFailingRoleService(RoleService):
    def _delete_role_files_sync(self, role_name: str) -> bool:
        raise RuntimeError("injected role delete failure")


class _LifecycleCoordinator:
    def __init__(self) -> None:
        self._locks: dict[str, AsyncReentrantLock] = {}
        self._deleted: set[str] = set()
        self._generations: dict[str, int] = {}

    async def session_lock(self, session_name: str) -> AsyncReentrantLock:
        return self._locks.setdefault(session_name, AsyncReentrantLock())

    async def cancel_jobs_for_session(self, _session_name: str) -> list[object]:
        return []

    async def mark_session_deleted(self, session_name: str) -> int:
        generation = self._generations.get(session_name, 0) + 1
        self._generations[session_name] = generation
        self._deleted.add(session_name)
        return generation

    async def restore_session(
        self,
        session_name: str,
        *,
        expected_deletion_generation: int | None = None,
    ) -> bool:
        current_generation = self._generations.get(session_name, 0)
        if (
            expected_deletion_generation is not None
            and expected_deletion_generation != current_generation
        ):
            return False
        self._deleted.discard(session_name)
        return True

    async def session_deletion_state(self, session_name: str) -> tuple[bool, int]:
        return (
            session_name in self._deleted,
            self._generations.get(session_name, 0),
        )


def _role_service(
    registry: RoleCardRegistry,
    session_store: SessionStore,
    *,
    service_type=RoleService,
    binding_lock: asyncio.Lock | None = None,
) -> tuple[RoleService, SessionLifecycleService]:
    lifecycle = SessionLifecycleService(
        session_store,
        coordinator=_LifecycleCoordinator(),
    )
    return service_type(
        registry,
        lifecycle,
        binding_lock=binding_lock,
    ), lifecycle
