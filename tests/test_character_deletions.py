from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from echobot.app.services.character_deletions import (
    CharacterDeletionJournal,
    CharacterDeletionJournalError,
    CharacterDeletionPendingError,
)
from echobot.app.services.character_mutations import (
    CharacterMutationJournal,
    CharacterMutationJournalError,
)
from echobot.app.services.character_profile_application import (
    CharacterMutationRollbackError,
    CharacterProfileApplicationService,
)
from echobot.app.services.character_profiles import CharacterProfileSettingsService
from echobot.app.services.model_profiles import ModelProfileService
from echobot.concurrency import AsyncReentrantLock
from echobot.orchestration import RoleCard, normalize_role_name


class CharacterDeletionJournalTests(unittest.TestCase):
    def test_persists_monotonic_stages_and_releases_completed_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "character_deletions.json"
            journal = CharacterDeletionJournal(path)

            journal.begin("Stage Host")
            journal.mark_stage("stage-host", "role_deleted")
            reloaded = CharacterDeletionJournal(path)

            self.assertEqual(["stage-host"], reloaded.pending_names())
            with self.assertRaises(CharacterDeletionPendingError):
                reloaded.ensure_available("stage-host")

            reloaded.mark_stage("stage-host", "memory_deleted")
            reloaded.mark_stage("stage-host", "settings_deleted")
            reloaded.clear_completed("stage-host")

            self.assertEqual([], reloaded.pending_names())
            self.assertFalse(path.exists())

    def test_rejects_out_of_order_stage_without_corrupting_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "character_deletions.json"
            journal = CharacterDeletionJournal(path)
            journal.begin("host")

            with self.assertRaises(CharacterDeletionJournalError):
                journal.mark_stage("host", "memory_deleted")

            self.assertFalse(CharacterDeletionJournal(path).get("host").role_deleted)


class CharacterMutationJournalTests(unittest.TestCase):
    def test_round_trips_snapshot_and_committed_stage(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "character_mutations.json"
            journal = CharacterMutationJournal(path)

            journal.begin(
                operation="update",
                target_role_name="renamed-host",
                original_role_name="host",
                original_prompt="Original prompt",
                emotion_maps=[{"emotion": "calm", "expression": "smile"}],
                runtime_bindings={"llm_model_id": "local"},
                model_profile_id="a",
            )
            reloaded = CharacterMutationJournal(path)
            record = reloaded.get()

            self.assertEqual("host", record.original_role_name)
            self.assertEqual("renamed-host", record.target_role_name)
            self.assertFalse(record.mutation_started)
            self.assertFalse(record.committed)

            reloaded.mark_mutation_started()
            self.assertTrue(CharacterMutationJournal(path).get().mutation_started)
            reloaded.mark_committed()
            self.assertTrue(CharacterMutationJournal(path).get().committed)
            reloaded.clear_committed()
            self.assertFalse(path.exists())

    def test_corrupt_journal_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "character_mutations.json"
            path.write_text('{"version": 1, "mutation": {}}', encoding="utf-8")

            with self.assertRaises(CharacterMutationJournalError):
                CharacterMutationJournal(path)


class CharacterMutationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_create_target_is_preserved_without_starting_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, _settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )

            with self.assertRaisesRegex(ValueError, "Role already exists"):
                await CharacterProfileApplicationService(runtime).create(
                    {"name": "host", "prompt": "replacement prompt"},
                )

            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertFalse((storage_root / "character_mutations.json").exists())

    async def test_existing_rename_target_is_preserved_without_starting_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, _settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )
            await roles.create_role("other", "other prompt")

            with self.assertRaisesRegex(ValueError, "Role already exists"):
                await CharacterProfileApplicationService(runtime).update(
                    "host",
                    {"name": "other"},
                )

            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual("other prompt", (await roles.get_role("other")).prompt)
            self.assertFalse((storage_root / "character_mutations.json").exists())

    async def test_plain_binding_lock_is_rejected_instead_of_deadlocking(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, _roles, _settings = _mutation_runtime(Path(temp_dir))
            runtime.session_binding_lock = asyncio.Lock()

            with self.assertRaisesRegex(TypeError, "AsyncReentrantLock"):
                await asyncio.wait_for(
                    CharacterProfileApplicationService(runtime).create(
                        {"name": "host", "prompt": "prompt"},
                    ),
                    timeout=0.5,
                )

    async def test_rename_rollback_error_preserves_nested_failure_causes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, _settings = _mutation_runtime(
                Path(temp_dir),
                role_name="host",
            )
            original_rename = roles.rename_role
            original_error = OSError("settings migration failure")
            rollback_error = OSError("role rename rollback failure")
            calls = 0

            async def rename_then_fail_rollback(
                old_name: str,
                new_name: str,
                *,
                prompt: str | None = None,
            ):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise rollback_error
                return await original_rename(old_name, new_name, prompt=prompt)

            roles.rename_role = rename_then_fail_rollback  # type: ignore[method-assign]
            service = CharacterProfileApplicationService(runtime)
            service._migrate_character_settings = AsyncMock(  # type: ignore[method-assign]
                side_effect=original_error,
            )

            with self.assertRaises(CharacterMutationRollbackError) as raised:
                await service._rename_character_transaction(
                    await roles.get_role("host"),
                    requested_name="renamed",
                    prompt="renamed prompt",
                    emotion_maps=[],
                    runtime_bindings={},
                    model_profile_id="",
                )

            self.assertIs(original_error, raised.exception.original_error)
            self.assertIsInstance(raised.exception.rollback_error, ExceptionGroup)
            self.assertIn(
                rollback_error,
                raised.exception.rollback_error.exceptions,
            )
            self.assertIs(raised.exception.rollback_error, raised.exception.__cause__)

    async def test_create_rolls_back_when_role_mutator_writes_then_raises(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, settings = _mutation_runtime(Path(temp_dir))
            original_create = roles.create_role

            async def create_then_fail(name: str, prompt: str):
                await original_create(name, prompt)
                raise OSError("injected post-write reload failure")

            roles.create_role = create_then_fail  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "post-write reload failure"):
                await CharacterProfileApplicationService(runtime).create(
                    {"name": "host", "prompt": "new prompt"},
                )

            self.assertFalse(await roles.exists("host"))
            self.assertEqual([], settings.emotion_maps_for_role("host"))
            self.assertFalse((Path(temp_dir) / "character_mutations.json").exists())

    async def test_update_rolls_back_when_role_mutator_writes_then_raises(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, _settings = _mutation_runtime(
                Path(temp_dir),
                role_name="host",
            )
            original_update = roles.update_role
            calls = 0

            async def update_then_fail(role_name: str, prompt: str):
                nonlocal calls
                calls += 1
                card = await original_update(role_name, prompt)
                if calls == 1:
                    raise OSError("injected post-write reload failure")
                return card

            roles.update_role = update_then_fail  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "post-write reload failure"):
                await CharacterProfileApplicationService(runtime).update(
                    "host",
                    {"prompt": "changed prompt"},
                )

            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertFalse((Path(temp_dir) / "character_mutations.json").exists())

    async def test_restart_rolls_back_interrupted_create(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, settings = _mutation_runtime(storage_root)
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="create",
                target_role_name="host",
                original_role_name=None,
                original_prompt=None,
                emotion_maps=[],
                runtime_bindings={},
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.create_role("host", "partial prompt")
            settings.set_runtime_bindings("host", {"default_channel_type": "telegram"})

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                reconciled = await CharacterProfileApplicationService(
                    runtime,
                ).reconcile_pending_mutations()

            self.assertEqual(["host"], reconciled)
            self.assertFalse(await roles.exists("host"))
            self.assertEqual(
                "",
                settings.runtime_bindings_for_role("host")["default_channel_type"],
            )
            self.assertFalse(journal.path.exists())

    async def test_restart_rolls_back_interrupted_update(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="update",
                target_role_name="host",
                original_role_name="host",
                original_prompt="original prompt",
                emotion_maps=[{"emotion": "calm"}],
                runtime_bindings=settings.runtime_bindings_for_role("host"),
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.update_role("host", "partial prompt")
            settings.set_emotion_maps("host", [{"emotion": "angry"}])

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                reconciled = await CharacterProfileApplicationService(
                    runtime,
                ).reconcile_pending_mutations()

            self.assertEqual(["host"], reconciled)
            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )
            self.assertFalse(journal.path.exists())

    async def test_restart_rolls_back_interrupted_rename_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="update",
                target_role_name="renamed",
                original_role_name="host",
                original_prompt="original prompt",
                emotion_maps=[{"emotion": "calm"}],
                runtime_bindings=settings.runtime_bindings_for_role("host"),
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.rename_role("host", "renamed", prompt="partial prompt")
            settings.clear_role("host")
            settings.set_emotion_maps("renamed", [{"emotion": "angry"}])

            service = CharacterProfileApplicationService(runtime)
            first = await service.reconcile_pending_mutations()
            second = await service.reconcile_pending_mutations()

            self.assertEqual(["renamed"], first)
            self.assertEqual([], second)
            self.assertTrue(await roles.exists("host"))
            self.assertFalse(await roles.exists("renamed"))
            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )

    async def test_restart_rolls_back_interrupted_import_create(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, settings = _mutation_runtime(storage_root)
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="import",
                target_role_name="imported",
                original_role_name=None,
                original_prompt=None,
                emotion_maps=[],
                runtime_bindings={},
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.create_role("imported", "partial import")
            settings.set_emotion_maps("imported", [{"emotion": "joy"}])

            reconciled = await CharacterProfileApplicationService(
                runtime,
            ).reconcile_pending_mutations()

            self.assertEqual(["imported"], reconciled)
            self.assertFalse(await roles.exists("imported"))
            self.assertEqual([], settings.emotion_maps_for_role("imported"))

    async def test_restart_rolls_back_interrupted_import_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="import",
                target_role_name="host",
                original_role_name="host",
                original_prompt="original prompt",
                emotion_maps=[{"emotion": "calm"}],
                runtime_bindings=settings.runtime_bindings_for_role("host"),
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.update_role("host", "partial import")
            settings.set_emotion_maps("host", [{"emotion": "angry"}])

            reconciled = await CharacterProfileApplicationService(
                runtime,
            ).reconcile_pending_mutations()

            self.assertEqual(["host"], reconciled)
            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )

    async def test_restart_keeps_committed_mutation_and_only_clears_journal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, _settings = _mutation_runtime(storage_root)
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="create",
                target_role_name="host",
                original_role_name=None,
                original_prompt=None,
                emotion_maps=[],
                runtime_bindings={},
                model_profile_id="",
            )
            journal.mark_mutation_started()
            await roles.create_role("host", "committed prompt")
            journal.mark_committed()

            reconciled = await CharacterProfileApplicationService(
                runtime,
            ).reconcile_pending_mutations()

            self.assertEqual([], reconciled)
            self.assertEqual("committed prompt", (await roles.get_role("host")).prompt)
            self.assertFalse(journal.path.exists())

    async def test_restart_clears_unstarted_create_without_deleting_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, _settings = _mutation_runtime(
                storage_root,
                role_name="host",
            )
            journal = CharacterMutationJournal(
                storage_root / "character_mutations.json",
            )
            journal.begin(
                operation="create",
                target_role_name="host",
                original_role_name=None,
                original_prompt=None,
                emotion_maps=[],
                runtime_bindings={},
                model_profile_id="",
            )

            reconciled = await CharacterProfileApplicationService(
                runtime,
            ).reconcile_pending_mutations()

            self.assertEqual([], reconciled)
            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertFalse(journal.path.exists())

    async def test_rollback_error_preserves_original_and_rollback_causes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, _settings = _mutation_runtime(Path(temp_dir))
            original_create = roles.create_role
            original_delete = roles.delete_role
            original_error = OSError("original write failure")
            rollback_error = OSError("rollback delete failure")

            async def create_then_fail(name: str, prompt: str):
                await original_create(name, prompt)
                raise original_error

            async def delete_then_fail(role_name: str):
                await original_delete(role_name)
                raise rollback_error

            roles.create_role = create_then_fail  # type: ignore[method-assign]
            roles.delete_role = delete_then_fail  # type: ignore[method-assign]

            with self.assertRaises(CharacterMutationRollbackError) as raised:
                await CharacterProfileApplicationService(runtime).create(
                    {"name": "host", "prompt": "new prompt"},
                )

            self.assertIs(original_error, raised.exception.original_error)
            self.assertIs(rollback_error, raised.exception.rollback_error)
            self.assertIs(rollback_error, raised.exception.__cause__)

    async def test_cancellation_waits_for_character_mutation_to_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            runtime, roles, _settings = _mutation_runtime(storage_root)
            original_create = roles.create_role
            role_written = asyncio.Event()
            release_create = asyncio.Event()

            async def blocked_create(name: str, prompt: str):
                card = await original_create(name, prompt)
                role_written.set()
                await release_create.wait()
                return card

            roles.create_role = blocked_create  # type: ignore[method-assign]
            task = asyncio.create_task(
                CharacterProfileApplicationService(runtime).create(
                    {"name": "host", "prompt": "committed prompt"},
                ),
            )
            await role_written.wait()
            task.cancel()
            release_create.set()

            with self.assertRaises(asyncio.CancelledError):
                await task

            self.assertEqual("committed prompt", (await roles.get_role("host")).prompt)
            self.assertFalse((storage_root / "character_mutations.json").exists())


class CharacterLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_restart_finishes_deletion_after_memory_cleanup_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            role_service = _StatefulRoleService("host")
            memory_support = SimpleNamespace(
                delete_character_with_receipt=AsyncMock(
                    side_effect=[RuntimeError("memory cleanup failed"), object()],
                ),
            )
            settings = _settings_service()
            profiles = _model_profile_service()
            runtime = _runtime(
                storage_root,
                role_service=role_service,
                memory_support=memory_support,
                settings=settings,
                profiles=profiles,
            )
            journal_path = storage_root / "character_deletions.json"

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                with self.assertRaisesRegex(RuntimeError, "memory cleanup failed"):
                    await CharacterProfileApplicationService(
                        runtime,
                        deletion_journal=CharacterDeletionJournal(journal_path),
                    ).delete("host")

                pending = CharacterDeletionJournal(journal_path).get("host")
                self.assertIsNotNone(pending)
                self.assertTrue(pending.role_deleted)
                self.assertFalse(pending.memory_deleted)
                self.assertFalse(await role_service.exists("host"))

                reconciled = await CharacterProfileApplicationService(
                    runtime,
                    deletion_journal=CharacterDeletionJournal(journal_path),
                ).reconcile_pending_deletions()

            self.assertEqual(["host"], reconciled)
            self.assertEqual([], CharacterDeletionJournal(journal_path).pending_names())
            self.assertEqual(2, memory_support.delete_character_with_receipt.await_count)
            settings.clear_role.assert_called_once_with("host")
            profiles.clear_role_binding.assert_called_once_with("host")
            self.assertEqual(1, role_service.delete_calls)

    async def test_restart_infers_role_commit_before_stage_mark(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            journal_path = storage_root / "character_deletions.json"
            journal = CharacterDeletionJournal(journal_path)
            journal.begin("host")
            role_service = _StatefulRoleService(None)
            memory_support = SimpleNamespace(
                delete_character_with_receipt=AsyncMock(return_value=object()),
            )
            runtime = _runtime(
                storage_root,
                role_service=role_service,
                memory_support=memory_support,
            )

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                reconciled = await CharacterProfileApplicationService(
                    runtime,
                    deletion_journal=CharacterDeletionJournal(journal_path),
                ).reconcile_pending_deletions()

            self.assertEqual(["host"], reconciled)
            self.assertEqual(0, role_service.delete_calls)
            memory_support.delete_character_with_receipt.assert_awaited_once()
            self.assertFalse(journal_path.exists())

    async def test_reconciliation_auto_loads_production_context_storage_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            journal_path = storage_root / "character_deletions.json"
            CharacterDeletionJournal(journal_path).begin("host")
            memory_support = SimpleNamespace(
                delete_character_with_receipt=AsyncMock(return_value=object()),
            )
            runtime = _runtime(
                storage_root,
                role_service=_StatefulRoleService(None),
                memory_support=memory_support,
            )
            del runtime.storage_root

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                reconciled = await CharacterProfileApplicationService(
                    runtime,
                ).reconcile_pending_deletions()

            self.assertEqual(["host"], reconciled)
            self.assertFalse(journal_path.exists())
            memory_support.delete_character_with_receipt.assert_awaited_once()

    async def test_cancellation_waits_for_durable_deletion_to_finish(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            storage_root = Path(temp_dir)
            journal_path = storage_root / "character_deletions.json"
            cleanup_started = asyncio.Event()
            release_cleanup = asyncio.Event()

            async def delete_memory(*_args, **_kwargs):
                cleanup_started.set()
                await release_cleanup.wait()
                return object()

            runtime = _runtime(
                storage_root,
                role_service=_StatefulRoleService("host"),
                memory_support=SimpleNamespace(
                    delete_character_with_receipt=AsyncMock(side_effect=delete_memory),
                ),
            )
            service = CharacterProfileApplicationService(
                runtime,
                deletion_journal=CharacterDeletionJournal(journal_path),
            )

            with patch(
                "echobot.app.services.character_profile_application.notify_all_runtime_contexts_changed",
                new=AsyncMock(),
            ):
                task = asyncio.create_task(service.delete("host"))
                await cleanup_started.wait()
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                release_cleanup.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task

            self.assertFalse(journal_path.exists())
            self.assertFalse(await runtime.role_service.exists("host"))

    async def test_pending_deletion_blocks_same_name_create(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = CharacterDeletionJournal(
                Path(temp_dir) / "character_deletions.json",
            )
            journal.begin("host")
            role_service = SimpleNamespace(create_role=AsyncMock())
            runtime = _validation_runtime(role_service=role_service)

            with self.assertRaises(CharacterDeletionPendingError):
                await CharacterProfileApplicationService(
                    runtime,
                    deletion_journal=journal,
                ).create({"name": "Host", "prompt": "prompt"})

            role_service.create_role.assert_not_awaited()

    async def test_pending_deletion_blocks_same_name_package_import(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            journal = CharacterDeletionJournal(
                Path(temp_dir) / "character_deletions.json",
            )
            journal.begin("host")
            role_service = SimpleNamespace(
                get_role=AsyncMock(),
                create_role=AsyncMock(),
                update_role=AsyncMock(),
            )
            runtime = _validation_runtime(role_service=role_service)

            with self.assertRaises(CharacterDeletionPendingError):
                await CharacterProfileApplicationService(
                    runtime,
                    deletion_journal=journal,
                ).import_package({"name": "Host"})

            role_service.get_role.assert_not_awaited()
            role_service.create_role.assert_not_awaited()
            role_service.update_role.assert_not_awaited()

    async def test_create_validates_every_binding_before_any_write(self) -> None:
        binding_services = {
            "model_profile_id": "model_profile_service",
            "llm_model_id": "llm_model_service",
            "voice_profile_id": "voice_model_service",
            "live2d_model_id": "live2d_model_service",
        }
        for field_name, service_name in binding_services.items():
            with self.subTest(field_name=field_name):
                role_service = SimpleNamespace(create_role=AsyncMock())
                runtime = _validation_runtime(role_service=role_service)
                target_service = getattr(runtime, service_name)
                getter_name = (
                    "get_profile"
                    if field_name == "model_profile_id"
                    else "get_runtime_profile"
                )
                getattr(target_service, getter_name).side_effect = ValueError("missing")

                with self.assertRaisesRegex(ValueError, "missing"):
                    await CharacterProfileApplicationService(runtime).create(
                        {
                            "name": "Host",
                            "prompt": "new prompt",
                            "emotion_maps": [{"emotion": "joy"}],
                            field_name: "missing",
                        },
                    )

                role_service.create_role.assert_not_awaited()
                runtime.character_profile_settings_service.set_emotion_maps.assert_not_called()
                runtime.character_profile_settings_service.set_runtime_bindings.assert_not_called()
                runtime.model_profile_service.set_role_binding.assert_not_called()

    async def test_update_validates_every_binding_before_prompt_or_settings_write(self) -> None:
        binding_services = {
            "model_profile_id": "model_profile_service",
            "llm_model_id": "llm_model_service",
            "voice_profile_id": "voice_model_service",
            "live2d_model_id": "live2d_model_service",
        }
        for field_name, service_name in binding_services.items():
            with self.subTest(field_name=field_name):
                role_service = SimpleNamespace(
                    get_role=AsyncMock(
                        return_value=SimpleNamespace(name="host", prompt="old prompt"),
                    ),
                    update_role=AsyncMock(),
                    rename_role=AsyncMock(),
                )
                runtime = _validation_runtime(role_service=role_service)
                target_service = getattr(runtime, service_name)
                getter_name = (
                    "get_profile"
                    if field_name == "model_profile_id"
                    else "get_runtime_profile"
                )
                getattr(target_service, getter_name).side_effect = ValueError("missing")

                with self.assertRaisesRegex(ValueError, "missing"):
                    await CharacterProfileApplicationService(runtime).update(
                        "host",
                        {
                            "name": "Renamed Host",
                            "prompt": "new prompt",
                            "emotion_maps": [{"emotion": "focused"}],
                            field_name: "missing",
                        },
                    )

                role_service.update_role.assert_not_awaited()
                role_service.rename_role.assert_not_awaited()
                runtime.character_profile_settings_service.set_emotion_maps.assert_not_called()
                runtime.character_profile_settings_service.set_runtime_bindings.assert_not_called()
                runtime.model_profile_service.set_role_binding.assert_not_called()

    async def test_create_failure_removes_partial_role_and_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, settings = _mutation_runtime(Path(temp_dir))
            original_set_runtime_bindings = settings.set_runtime_bindings

            def fail_runtime_bindings(_role_name, _updates):
                raise OSError("injected Character settings failure")

            settings.set_runtime_bindings = fail_runtime_bindings  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "settings failure"):
                await CharacterProfileApplicationService(runtime).create(
                    {
                        "name": "host",
                        "prompt": "new prompt",
                        "emotion_maps": [{"emotion": "joy"}],
                        "default_channel_type": "web",
                    },
                )
            settings.set_runtime_bindings = original_set_runtime_bindings  # type: ignore[method-assign]

            self.assertFalse(await roles.exists("host"))
            self.assertEqual([], settings.emotion_maps_for_role("host"))
            self.assertEqual(
                "",
                settings.runtime_bindings_for_role("host")["default_channel_type"],
            )

    async def test_update_failure_restores_prompt_and_all_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, settings = _mutation_runtime(Path(temp_dir), role_name="host")
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            settings.set_runtime_bindings(
                "host",
                {"default_channel_type": "telegram"},
            )
            original_set_runtime_bindings = settings.set_runtime_bindings
            calls = 0

            def fail_once(role_name, updates):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("injected Character update failure")
                return original_set_runtime_bindings(role_name, updates)

            settings.set_runtime_bindings = fail_once  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "update failure"):
                await CharacterProfileApplicationService(runtime).update(
                    "host",
                    {
                        "prompt": "changed prompt",
                        "emotion_maps": [{"emotion": "angry"}],
                        "default_channel_type": "discord",
                    },
                )
            settings.set_runtime_bindings = original_set_runtime_bindings  # type: ignore[method-assign]

            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )
            self.assertEqual(
                "telegram",
                settings.runtime_bindings_for_role("host")["default_channel_type"],
            )

    async def test_import_failure_restores_overwritten_character(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, settings = _mutation_runtime(Path(temp_dir), role_name="host")
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            settings.set_runtime_bindings(
                "host",
                {"default_channel_type": "telegram"},
            )
            original_set_runtime_bindings = settings.set_runtime_bindings
            calls = 0

            def fail_once(role_name, updates):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("injected Character import failure")
                return original_set_runtime_bindings(role_name, updates)

            settings.set_runtime_bindings = fail_once  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "import failure"):
                await CharacterProfileApplicationService(runtime).import_package(
                    {
                        "name": "host",
                        "prompt": "imported prompt",
                        "overwrite": True,
                        "emotion_maps": [{"emotion": "joy"}],
                        "model_profile_id": "",
                        "llm_model_id": "",
                        "voice_profile_id": "",
                        "live2d_model_id": "",
                        "default_channel_type": "discord",
                        "default_channel_integration_id": "",
                    },
                )
            settings.set_runtime_bindings = original_set_runtime_bindings  # type: ignore[method-assign]

            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )
            self.assertEqual(
                "telegram",
                settings.runtime_bindings_for_role("host")["default_channel_type"],
            )

    async def test_renamed_update_failure_restores_original_character_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            runtime, roles, settings = _mutation_runtime(Path(temp_dir), role_name="host")
            settings.set_emotion_maps("host", [{"emotion": "calm"}])
            original_set_emotion_maps = settings.set_emotion_maps
            renamed_writes = 0

            def fail_second_renamed_write(role_name, emotion_maps):
                nonlocal renamed_writes
                if normalize_role_name(role_name) == "renamed":
                    renamed_writes += 1
                    if renamed_writes == 2:
                        raise OSError("injected renamed Character failure")
                return original_set_emotion_maps(role_name, emotion_maps)

            settings.set_emotion_maps = fail_second_renamed_write  # type: ignore[method-assign]
            with self.assertRaisesRegex(OSError, "renamed Character failure"):
                await CharacterProfileApplicationService(runtime).update(
                    "host",
                    {
                        "name": "renamed",
                        "prompt": "renamed prompt",
                        "emotion_maps": [{"emotion": "angry"}],
                    },
                )
            settings.set_emotion_maps = original_set_emotion_maps  # type: ignore[method-assign]

            self.assertTrue(await roles.exists("host"))
            self.assertFalse(await roles.exists("renamed"))
            self.assertEqual("original prompt", (await roles.get_role("host")).prompt)
            self.assertEqual(
                "calm",
                settings.emotion_maps_for_role("host")[0]["emotion"],
            )


class _MutationRoleService:
    def __init__(self, role_name: str | None = None) -> None:
        self._cards: dict[str, RoleCard] = {}
        if role_name is not None:
            normalized_name = normalize_role_name(role_name)
            self._cards[normalized_name] = RoleCard(
                name=normalized_name,
                prompt="original prompt",
            )

    async def get_role(self, role_name: str) -> RoleCard:
        normalized_name = normalize_role_name(role_name)
        card = self._cards.get(normalized_name)
        if card is None:
            raise ValueError(f"Role not found: {normalized_name}")
        return RoleCard(name=card.name, prompt=card.prompt)

    async def create_role(self, name: str, prompt: str) -> RoleCard:
        normalized_name = normalize_role_name(name)
        if normalized_name in self._cards:
            raise ValueError(f"Role already exists: {normalized_name}")
        card = RoleCard(name=normalized_name, prompt=str(prompt).strip())
        self._cards[normalized_name] = card
        return await self.get_role(normalized_name)

    async def update_role(self, role_name: str, prompt: str) -> RoleCard:
        normalized_name = normalize_role_name(role_name)
        await self.get_role(normalized_name)
        self._cards[normalized_name] = RoleCard(
            name=normalized_name,
            prompt=str(prompt).strip(),
        )
        return await self.get_role(normalized_name)

    async def rename_role(
        self,
        old_name: str,
        new_name: str,
        *,
        prompt: str | None = None,
    ) -> RoleCard:
        normalized_old_name = normalize_role_name(old_name)
        normalized_new_name = normalize_role_name(new_name)
        card = await self.get_role(normalized_old_name)
        if normalized_new_name != normalized_old_name and normalized_new_name in self._cards:
            raise ValueError(f"Role already exists: {normalized_new_name}")
        self._cards.pop(normalized_old_name)
        self._cards[normalized_new_name] = RoleCard(
            name=normalized_new_name,
            prompt=card.prompt if prompt is None else str(prompt).strip(),
        )
        return await self.get_role(normalized_new_name)

    async def delete_role(self, role_name: str) -> str:
        normalized_name = normalize_role_name(role_name)
        await self.get_role(normalized_name)
        self._cards.pop(normalized_name)
        return normalized_name

    async def exists(self, role_name: str) -> bool:
        return normalize_role_name(role_name) in self._cards


class _StatefulRoleService:
    def __init__(self, role_name: str | None) -> None:
        self._role_name = role_name
        self.delete_calls = 0

    async def get_role(self, role_name: str):
        if self._role_name != role_name:
            raise ValueError(f"Role not found: {role_name}")
        return SimpleNamespace(name=role_name, prompt="prompt")

    async def delete_role(self, role_name: str) -> str:
        await self.get_role(role_name)
        self._role_name = None
        self.delete_calls += 1
        return role_name

    async def exists(self, role_name: str) -> bool:
        return self._role_name == role_name


def _settings_service():
    return SimpleNamespace(
        clear_model_profile_binding=Mock(),
        clear_role=Mock(),
        set_emotion_maps=Mock(),
        set_runtime_bindings=Mock(),
    )


def _model_profile_service():
    return SimpleNamespace(
        clear_role_binding=Mock(return_value={"profiles": []}),
        set_role_binding=Mock(),
        get_profile=Mock(return_value={}),
    )


def _runtime(
    storage_root: Path,
    *,
    role_service,
    memory_support,
    settings=None,
    profiles=None,
):
    return SimpleNamespace(
        storage_root=storage_root,
        role_service=role_service,
        context=SimpleNamespace(
            storage_root=storage_root,
            owner_user_id="owner-a",
            memory_support=memory_support,
        ),
        character_profile_settings_service=settings or _settings_service(),
        model_profile_service=profiles or _model_profile_service(),
    )


def _validation_runtime(*, role_service):
    runtime = SimpleNamespace(
        role_service=role_service,
        context=None,
        session_service=None,
        character_profile_settings_service=_settings_service(),
        model_profile_service=_model_profile_service(),
        llm_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
        voice_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
        live2d_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
    )
    return runtime


def _mutation_runtime(
    storage_root: Path,
    *,
    role_name: str | None = None,
):
    roles = _MutationRoleService(role_name)
    settings = CharacterProfileSettingsService(storage_root)
    profiles = ModelProfileService(storage_root)
    runtime = SimpleNamespace(
        storage_root=storage_root,
        session_binding_lock=AsyncReentrantLock(),
        role_service=roles,
        context=None,
        session_service=None,
        character_profile_settings_service=settings,
        model_profile_service=profiles,
        llm_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
        voice_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
        live2d_model_service=SimpleNamespace(get_runtime_profile=Mock(return_value={})),
    )
    return runtime, roles, settings
