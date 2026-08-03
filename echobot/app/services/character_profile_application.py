from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import Any

from ...concurrency import AsyncReentrantLock
from ...naming import normalize_name_token
from ...orchestration import DEFAULT_ROLE_NAME, RoleCard, normalize_role_name
from .character_deletions import (
    CharacterDeletionJournal,
    CharacterDeletionRecord,
    DEFAULT_CHARACTER_DELETION_JOURNAL_NAME,
)
from .character_mutations import (
    CharacterMutationJournal,
    CharacterMutationRecord,
    DEFAULT_CHARACTER_MUTATION_JOURNAL_NAME,
)
from .character_profiles import normalize_emotion_maps
from .model_profile_compat import model_profiles_payload
from .runtime_profile_composer import (
    SPLIT_RUNTIME_PROFILE_FIELDS,
    apply_runtime_profile_for_role,
)
from .runtime_context_events import (
    notify_all_runtime_contexts_changed,
    notify_roles_runtime_context_changed,
)


logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CharacterProfileState:
    card: RoleCard
    profile_payload: dict[str, Any]
    emotion_maps: list[dict[str, str]]
    runtime_bindings: dict[str, str]


@dataclass(slots=True)
class _CharacterMutationSnapshot:
    card: RoleCard | None
    emotion_maps: list[dict[str, str]]
    runtime_bindings: dict[str, str]
    model_profile_id: str


class CharacterMutationRollbackError(RuntimeError):
    """Preserve both the failed mutation and its failed compensation."""

    def __init__(
        self,
        operation: str,
        original_error: BaseException,
        rollback_error: BaseException,
    ) -> None:
        self.operation = operation
        self.original_error = original_error
        self.rollback_error = rollback_error
        super().__init__(
            f"Character {operation} failed and rollback was incomplete: "
            f"{type(rollback_error).__name__}: {rollback_error}",
        )


class _CharacterMutationCompensatedError(Exception):
    """Internal signal that a nested mutation already restored its snapshot."""

    def __init__(self, original_error: BaseException) -> None:
        self.original_error = original_error
        super().__init__(str(original_error))


def _durable_character_mutation(method):
    """Serialize Character writes and let an in-flight transaction finish on cancel."""

    @wraps(method)
    async def wrapped(self, *args, **kwargs):
        async def run_transaction():
            lock = getattr(self._runtime, "session_binding_lock", None)
            if lock is None:
                return await method(self, *args, **kwargs)
            if not isinstance(lock, AsyncReentrantLock):
                raise TypeError(
                    "Character mutations require AsyncReentrantLock for "
                    "session_binding_lock",
                )
            async with lock:
                return await method(self, *args, **kwargs)

        task = asyncio.create_task(run_transaction())
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError as cancellation:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            task.result()
            raise cancellation

    return wrapped


class CharacterProfileApplicationService:
    """Coordinate character mutations across roles, settings, and runtime profiles."""

    def __init__(
        self,
        runtime: Any,
        *,
        deletion_journal: CharacterDeletionJournal | None = None,
        mutation_journal: CharacterMutationJournal | None = None,
    ) -> None:
        self._runtime = runtime
        self._deletion_journal = deletion_journal
        self._deletion_journal_loaded = deletion_journal is not None
        self._mutation_journal = mutation_journal
        self._mutation_journal_loaded = mutation_journal is not None

    async def get(self, role_name: str) -> CharacterProfileState:
        card = await self._runtime.role_service.get_role(role_name)
        profile_payload = await model_profiles_payload(self._runtime)
        return await self._state(card, profile_payload)

    @_durable_character_mutation
    async def create(self, payload: dict[str, Any]) -> CharacterProfileState:
        emotion_maps = normalize_emotion_maps(payload.get("emotion_maps", []))
        await self._validate_runtime_bindings_payload(payload)
        requested_name = str(payload.get("name") or "").strip()
        target_role_name = _normalized_character_mutation_target(requested_name)
        await self._ensure_new_character_name_available(target_role_name)
        snapshot = _CharacterMutationSnapshot(None, [], {}, "")
        mutation_journal = await self._begin_character_mutation(
            operation="create",
            snapshot=snapshot,
            target_role_name=target_role_name,
        )
        current_role_name: str | None = target_role_name
        try:
            await self._start_character_mutation(mutation_journal)
            card = await self._runtime.role_service.create_role(
                requested_name,
                str(payload.get("prompt") or ""),
            )
            current_role_name = card.name
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.set_emotion_maps,
                card.name,
                emotion_maps,
            )
            await self._set_runtime_bindings_from_payload(card.name, payload)
            model_profile_id = str(payload.get("model_profile_id") or "")
            profile_payload = await self._set_or_clear_binding(
                card.name,
                model_profile_id,
            )
            profile_payload = await self._activate_binding_for_current_role(
                card.name,
                model_profile_id,
                profile_payload,
            )
            profile_payload = await model_profiles_payload(self._runtime)
            state = await self._state(card, profile_payload)
            await self._commit_character_mutation(mutation_journal)
        except BaseException as original_error:
            await self._raise_after_character_rollback(
                operation="create",
                snapshot=snapshot,
                current_role_name=current_role_name,
                original_error=original_error,
                mutation_journal=mutation_journal,
            )
            raise AssertionError("unreachable")
        await notify_roles_runtime_context_changed(
            self._runtime,
            {card.name},
            reason="character_runtime_binding_created",
        )
        return state

    @_durable_character_mutation
    async def update(
        self,
        role_name: str,
        payload: dict[str, Any],
    ) -> CharacterProfileState:
        card = await self._runtime.role_service.get_role(role_name)
        if card.name == DEFAULT_ROLE_NAME:
            raise ValueError("Default role card cannot be modified from the web console")
        normalized_emotion_maps = None
        if payload.get("emotion_maps") is not None:
            normalized_emotion_maps = normalize_emotion_maps(
                payload.get("emotion_maps", []),
            )
        await self._validate_runtime_bindings_payload(payload)
        await self._ensure_character_name_available(card.name)
        renamed_from = ""
        if "name" in payload and payload.get("name") is not None:
            if not str(payload.get("name") or "").strip():
                raise ValueError("Role name cannot be empty")

        requested_name = str(payload.get("name") or "").strip()
        target_role_name = card.name
        if requested_name:
            target_role_name = _normalized_character_mutation_target(requested_name)
        if target_role_name != card.name:
            await self._ensure_new_character_name_available(target_role_name)
        snapshot = await self._character_mutation_snapshot(card)
        mutation_journal = await self._begin_character_mutation(
            operation="update",
            snapshot=snapshot,
            target_role_name=target_role_name,
        )
        current_role_name = target_role_name
        try:
            await self._start_character_mutation(mutation_journal)
            if target_role_name != card.name:
                old_role_name = card.name
                card = await self._rename_character_transaction(
                    card,
                    requested_name=requested_name,
                    prompt=payload.get("prompt"),
                    emotion_maps=snapshot.emotion_maps,
                    runtime_bindings=snapshot.runtime_bindings,
                    model_profile_id=snapshot.model_profile_id,
                )
                current_role_name = card.name
                renamed_from = old_role_name
            elif payload.get("prompt") is not None:
                card = await self._runtime.role_service.update_role(
                    card.name,
                    str(payload.get("prompt") or ""),
                )

            if normalized_emotion_maps is not None:
                await asyncio.to_thread(
                    self._runtime.character_profile_settings_service.set_emotion_maps,
                    card.name,
                    normalized_emotion_maps,
                )

            await self._set_runtime_bindings_from_payload(card.name, payload)

            if payload.get("clear_model_profile_binding"):
                profile_payload = await self._clear_model_profile_binding(card.name)
            elif (
                "model_profile_id" in payload
                and payload.get("model_profile_id") is not None
            ):
                profile_payload = await self._set_or_clear_binding(
                    card.name,
                    str(payload.get("model_profile_id") or ""),
                )
            else:
                profile_payload = await model_profiles_payload(self._runtime)
            profile_payload = await self._activate_binding_for_current_role(
                card.name,
                str(payload.get("model_profile_id") or ""),
                profile_payload,
            )
            profile_payload = await model_profiles_payload(self._runtime)
            state = await self._state(card, profile_payload)
            await self._commit_character_mutation(mutation_journal)
        except _CharacterMutationCompensatedError as compensated:
            if mutation_journal is not None:
                try:
                    await asyncio.to_thread(mutation_journal.clear_rolled_back)
                except BaseException as rollback_error:
                    raise CharacterMutationRollbackError(
                        "update",
                        compensated.original_error,
                        rollback_error,
                    ) from rollback_error
            raise compensated.original_error
        except BaseException as original_error:
            await self._raise_after_character_rollback(
                operation="update",
                snapshot=snapshot,
                current_role_name=current_role_name,
                original_error=original_error,
                mutation_journal=mutation_journal,
            )
            raise AssertionError("unreachable")
        affected_roles = {card.name}
        if renamed_from:
            affected_roles.add(renamed_from)
        await notify_roles_runtime_context_changed(
            self._runtime,
            affected_roles,
            reason="character_runtime_binding_updated",
        )
        return state

    async def _rename_character_transaction(
        self,
        original_card: RoleCard,
        *,
        requested_name: str,
        prompt: Any,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> RoleCard:
        old_role_name = original_card.name
        renamed_card = await self._runtime.role_service.rename_role(
            old_role_name,
            requested_name,
            prompt=prompt,
        )
        memory_support = getattr(self._runtime.context, "memory_support", None)
        memory_renamed = False
        settings_migration_started = False
        try:
            if memory_support is not None:
                await memory_support.rename_character(
                    old_role_name,
                    renamed_card.name,
                    actor_user_id=self._runtime.context.owner_user_id,
                    reason="character renamed",
                )
                memory_renamed = True
            settings_migration_started = True
            await self._migrate_character_settings(
                old_role_name=old_role_name,
                new_role_name=renamed_card.name,
                emotion_maps=emotion_maps,
                runtime_bindings=runtime_bindings,
                model_profile_id=model_profile_id,
            )
        except BaseException as original_error:
            rollback_errors: list[Exception] = []
            if settings_migration_started:
                try:
                    await self._restore_character_settings(
                        old_role_name=old_role_name,
                        new_role_name=renamed_card.name,
                        emotion_maps=emotion_maps,
                        runtime_bindings=runtime_bindings,
                        model_profile_id=model_profile_id,
                    )
                except Exception as error:
                    rollback_errors.append(error)
            if memory_renamed:
                try:
                    await memory_support.rename_character(
                        renamed_card.name,
                        old_role_name,
                        actor_user_id=self._runtime.context.owner_user_id,
                        reason="character rename rolled back",
                    )
                except Exception as error:
                    rollback_errors.append(error)
            try:
                await self._runtime.role_service.rename_role(
                    renamed_card.name,
                    old_role_name,
                    prompt=original_card.prompt,
                )
            except Exception as error:
                rollback_errors.append(error)
            if rollback_errors:
                rollback_group = ExceptionGroup(
                    "Character rename rollback failures",
                    rollback_errors,
                )
                raise CharacterMutationRollbackError(
                    "rename",
                    original_error,
                    rollback_group,
                ) from rollback_group
            raise _CharacterMutationCompensatedError(original_error) from original_error
        return renamed_card

    async def _restore_character_settings(
        self,
        *,
        old_role_name: str,
        new_role_name: str,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> None:
        settings = self._runtime.character_profile_settings_service
        profiles = self._runtime.model_profile_service
        await asyncio.to_thread(settings.clear_role, new_role_name)
        await asyncio.to_thread(profiles.clear_role_binding, new_role_name)
        await asyncio.to_thread(settings.clear_role, old_role_name)
        await asyncio.to_thread(profiles.clear_role_binding, old_role_name)
        await asyncio.to_thread(
            settings.set_emotion_maps,
            old_role_name,
            emotion_maps,
        )
        await asyncio.to_thread(
            settings.set_runtime_bindings,
            old_role_name,
            runtime_bindings,
        )
        if model_profile_id:
            await asyncio.to_thread(
                settings.set_model_profile_binding,
                old_role_name,
                model_profile_id,
            )
            await asyncio.to_thread(
                profiles.set_role_binding,
                old_role_name,
                model_profile_id,
            )

    @_durable_character_mutation
    async def import_package(
        self,
        package: dict[str, Any],
    ) -> CharacterProfileState:
        package_name = str(package["name"])
        target_role_name = _normalized_character_mutation_target(package_name)
        await self._ensure_character_name_available(package_name)
        emotion_maps = normalize_emotion_maps(package["emotion_maps"])
        runtime_bindings = {
            "llm_model_id": await self._existing_model_profile_id(
                package["llm_model_id"],
            ),
            "voice_profile_id": await self._existing_model_profile_id(
                package["voice_profile_id"],
            ),
            "live2d_model_id": await self._existing_model_profile_id(
                package["live2d_model_id"],
            ),
            "default_channel_type": str(package["default_channel_type"]),
            "default_channel_integration_id": str(
                package["default_channel_integration_id"],
            ),
        }
        model_profile_id = await self._existing_model_profile_id(
            package["model_profile_id"],
        )
        try:
            existing_card = await self._runtime.role_service.get_role(package_name)
        except ValueError:
            existing_card = None
        if existing_card is not None and not package["overwrite"]:
            raise ValueError(f"Role already exists: {existing_card.name}")

        snapshot = (
            await self._character_mutation_snapshot(existing_card)
            if existing_card is not None
            else _CharacterMutationSnapshot(None, [], {}, "")
        )
        mutation_journal = await self._begin_character_mutation(
            operation="import",
            snapshot=snapshot,
            target_role_name=target_role_name,
        )
        current_role_name: str | None = target_role_name
        try:
            await self._start_character_mutation(mutation_journal)
            if existing_card is not None:
                card = await self._runtime.role_service.update_role(
                    existing_card.name,
                    str(package["prompt"]),
                )
            else:
                card = await self._runtime.role_service.create_role(
                    package_name,
                    str(package["prompt"]),
                )
            current_role_name = card.name
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.set_emotion_maps,
                card.name,
                emotion_maps,
            )
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.set_runtime_bindings,
                card.name,
                runtime_bindings,
            )
            profile_payload = await self._set_or_clear_binding(
                card.name,
                model_profile_id,
            )
            profile_payload = await model_profiles_payload(self._runtime)
            state = await self._state(card, profile_payload)
            await self._commit_character_mutation(mutation_journal)
        except BaseException as original_error:
            await self._raise_after_character_rollback(
                operation="import",
                snapshot=snapshot,
                current_role_name=current_role_name,
                original_error=original_error,
                mutation_journal=mutation_journal,
            )
            raise AssertionError("unreachable")
        await notify_roles_runtime_context_changed(
            self._runtime,
            {card.name},
            reason="character_runtime_binding_imported",
        )
        return state

    @_durable_character_mutation
    async def reconcile_pending_mutations(self) -> list[str]:
        """Roll back an interrupted mutation before the runtime accepts work."""

        mutation_journal = await self._load_mutation_journal()
        if mutation_journal is None:
            return []
        record = await asyncio.to_thread(mutation_journal.get)
        if record is None:
            return []
        if record.committed:
            await asyncio.to_thread(mutation_journal.clear_committed)
            return []
        if not record.mutation_started:
            await asyncio.to_thread(mutation_journal.clear_rolled_back)
            return []

        snapshot = _snapshot_from_mutation_record(record)
        try:
            await self._restore_character_mutation(
                snapshot,
                current_role_name=record.target_role_name,
            )
            await asyncio.to_thread(mutation_journal.clear_rolled_back)
        except BaseException as rollback_error:
            raise RuntimeError(
                "Interrupted Character mutation could not be reconciled",
            ) from rollback_error

        await notify_all_runtime_contexts_changed(
            self._runtime,
            reason="character_mutations_reconciled",
        )
        return [record.target_role_name]

    @_durable_character_mutation
    async def delete(self, role_name: str) -> str:
        await self._require_no_pending_mutation()
        deletion_journal = await self._load_deletion_journal()
        if deletion_journal is None:
            return await self._delete_with_rollback(role_name)

        card = await self._runtime.role_service.get_role(role_name)
        await asyncio.to_thread(deletion_journal.begin, card.name)
        try:
            deleted_name = await self._runtime.role_service.delete_role(card.name)
        except BaseException:
            if await self._role_exists(card.name):
                await asyncio.to_thread(
                    deletion_journal.abandon_before_role_deletion,
                    card.name,
                )
            raise

        record = await asyncio.to_thread(
            deletion_journal.mark_stage,
            card.name,
            "role_deleted",
        )
        await self._finish_durable_deletion(deletion_journal, record)
        await notify_all_runtime_contexts_changed(
            self._runtime,
            reason="character_deleted",
        )
        return deleted_name

    @_durable_character_mutation
    async def reconcile_pending_deletions(self) -> list[str]:
        """Finish Character deletions left behind by a process interruption."""

        deletion_journal = await self._load_deletion_journal()
        if deletion_journal is None:
            return []

        reconciled: list[str] = []
        pending_names = await asyncio.to_thread(deletion_journal.pending_names)
        for role_name in pending_names:
            record = await asyncio.to_thread(deletion_journal.get, role_name)
            if record is None:
                continue
            if not record.role_deleted:
                if await self._role_exists(role_name):
                    await self._runtime.role_service.delete_role(role_name)
                record = await asyncio.to_thread(
                    deletion_journal.mark_stage,
                    role_name,
                    "role_deleted",
                )
            await self._finish_durable_deletion(deletion_journal, record)
            reconciled.append(role_name)

        if reconciled:
            await notify_all_runtime_contexts_changed(
                self._runtime,
                reason="character_deletions_reconciled",
            )
        return reconciled

    async def _finish_durable_deletion(
        self,
        deletion_journal: CharacterDeletionJournal,
        record: CharacterDeletionRecord,
    ) -> None:
        role_name = record.role_name
        if not record.memory_deleted:
            memory_support = getattr(self._runtime.context, "memory_support", None)
            if memory_support is not None:
                await memory_support.delete_character_with_receipt(
                    role_name,
                    actor_user_id=self._runtime.context.owner_user_id,
                    reason="character deleted",
                )
            record = await asyncio.to_thread(
                deletion_journal.mark_stage,
                role_name,
                "memory_deleted",
            )

        if not record.settings_deleted:
            await self._clear_model_profile_binding(role_name)
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.clear_role,
                role_name,
            )
            record = await asyncio.to_thread(
                deletion_journal.mark_stage,
                role_name,
                "settings_deleted",
            )

        await asyncio.to_thread(deletion_journal.clear_completed, role_name)

    async def _delete_with_rollback(self, role_name: str) -> str:
        """Retain the legacy in-memory transaction for isolated test runtimes."""

        card = await self._runtime.role_service.get_role(role_name)
        emotion_maps = await self._emotion_maps_for_role(card.name)
        runtime_bindings = await self._runtime_bindings_for_role(card.name)
        model_profile_id = await asyncio.to_thread(
            self._runtime.character_profile_settings_service.model_profile_id_for_role,
            card.name,
        )
        memory_support = getattr(self._runtime.context, "memory_support", None)
        deletion_receipt = None
        settings_cleanup_started = False
        try:
            if memory_support is not None:
                deletion_receipt = await memory_support.delete_character_with_receipt(
                    card.name,
                    actor_user_id=self._runtime.context.owner_user_id,
                    reason="character deleted",
                )
            settings_cleanup_started = True
            await self._clear_model_profile_binding(card.name)
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.clear_role,
                card.name,
            )
            deleted_name = await self._runtime.role_service.delete_role(card.name)
        except BaseException as original_error:
            rollback_errors: list[Exception] = []
            if settings_cleanup_started:
                try:
                    await self._restore_deleted_character_settings(
                        role_name=card.name,
                        emotion_maps=emotion_maps,
                        runtime_bindings=runtime_bindings,
                        model_profile_id=model_profile_id,
                    )
                except Exception as error:
                    rollback_errors.append(error)
            if memory_support is not None and deletion_receipt is not None:
                try:
                    await memory_support.restore_character_delete(
                        deletion_receipt,
                        actor_user_id=self._runtime.context.owner_user_id,
                        reason="character deletion rolled back",
                    )
                except Exception as error:
                    rollback_errors.append(error)
            if rollback_errors:
                rollback_group = ExceptionGroup(
                    "Character deletion rollback failures",
                    rollback_errors,
                )
                raise CharacterMutationRollbackError(
                    "delete",
                    original_error,
                    rollback_group,
                ) from rollback_group
            raise
        # Deletion can also normalize sessions that referenced the removed role;
        # invalidate the user-scoped catalog so no session keeps stale fallback data.
        await notify_all_runtime_contexts_changed(
            self._runtime,
            reason="character_deleted",
        )
        return deleted_name

    async def _load_mutation_journal(self) -> CharacterMutationJournal | None:
        if self._mutation_journal_loaded:
            return self._mutation_journal

        storage_root = self._storage_root()
        if storage_root is not None:
            journal_path = storage_root / DEFAULT_CHARACTER_MUTATION_JOURNAL_NAME
            self._mutation_journal = await asyncio.to_thread(
                CharacterMutationJournal,
                journal_path,
            )
        self._mutation_journal_loaded = True
        return self._mutation_journal

    async def _begin_character_mutation(
        self,
        *,
        operation: str,
        snapshot: _CharacterMutationSnapshot,
        target_role_name: str,
    ) -> CharacterMutationJournal | None:
        mutation_journal = await self._load_mutation_journal()
        if mutation_journal is None:
            return None
        original_card = snapshot.card
        await asyncio.to_thread(
            mutation_journal.begin,
            operation=operation,
            target_role_name=target_role_name,
            original_role_name=(
                original_card.name if original_card is not None else None
            ),
            original_prompt=(
                original_card.prompt if original_card is not None else None
            ),
            emotion_maps=snapshot.emotion_maps,
            runtime_bindings=snapshot.runtime_bindings,
            model_profile_id=snapshot.model_profile_id,
        )
        return mutation_journal

    async def _commit_character_mutation(
        self,
        mutation_journal: CharacterMutationJournal | None,
    ) -> None:
        if mutation_journal is None:
            return
        await asyncio.to_thread(mutation_journal.mark_committed)
        try:
            await asyncio.to_thread(mutation_journal.clear_committed)
        except OSError:
            # The committed marker makes startup recovery deterministic. A later
            # startup or mutation will retry this non-critical journal cleanup.
            logger.warning(
                "Committed Character mutation journal could not be removed",
                exc_info=True,
            )

    async def _start_character_mutation(
        self,
        mutation_journal: CharacterMutationJournal | None,
    ) -> None:
        if mutation_journal is None:
            return
        await asyncio.to_thread(mutation_journal.mark_mutation_started)

    async def _require_no_pending_mutation(self) -> None:
        mutation_journal = await self._load_mutation_journal()
        if mutation_journal is None:
            return
        record = await asyncio.to_thread(mutation_journal.get)
        if record is None:
            return
        if record.committed:
            await asyncio.to_thread(mutation_journal.clear_committed)
            return
        raise RuntimeError("Character mutation recovery is still pending")

    async def _load_deletion_journal(self) -> CharacterDeletionJournal | None:
        if self._deletion_journal_loaded:
            return self._deletion_journal

        storage_root = self._storage_root()

        if storage_root is not None:
            journal_path = storage_root / DEFAULT_CHARACTER_DELETION_JOURNAL_NAME
            self._deletion_journal = await asyncio.to_thread(
                CharacterDeletionJournal,
                journal_path,
            )
        self._deletion_journal_loaded = True
        return self._deletion_journal

    def _storage_root(self) -> Path | None:
        storage_root = getattr(self._runtime, "storage_root", None)
        context = getattr(self._runtime, "context", None)
        if storage_root is None and context is not None:
            storage_root = getattr(context, "storage_root", None)
        if storage_root is None:
            model_profiles = getattr(self._runtime, "model_profile_service", None)
            storage_root = getattr(model_profiles, "storage_root", None)
        return Path(storage_root) if storage_root is not None else None

    async def _ensure_character_name_available(self, role_name: str) -> None:
        deletion_journal = await self._load_deletion_journal()
        if deletion_journal is None:
            return
        await asyncio.to_thread(deletion_journal.ensure_available, role_name)

    async def _ensure_new_character_name_available(self, role_name: str) -> None:
        await self._ensure_character_name_available(role_name)
        existing = await self._role_card_or_none(role_name)
        if existing is not None:
            raise ValueError(f"Role already exists: {existing.name}")

    async def _role_exists(self, role_name: str) -> bool:
        try:
            await self._runtime.role_service.get_role(role_name)
        except ValueError:
            return False
        return True

    async def _restore_deleted_character_settings(
        self,
        *,
        role_name: str,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> None:
        settings = self._runtime.character_profile_settings_service
        profiles = self._runtime.model_profile_service
        await asyncio.to_thread(settings.clear_role, role_name)
        await asyncio.to_thread(profiles.clear_role_binding, role_name)
        await asyncio.to_thread(settings.set_emotion_maps, role_name, emotion_maps)
        await asyncio.to_thread(settings.set_runtime_bindings, role_name, runtime_bindings)
        if model_profile_id:
            await asyncio.to_thread(profiles.set_role_binding, role_name, model_profile_id)

    async def _character_mutation_snapshot(
        self,
        card: RoleCard,
    ) -> _CharacterMutationSnapshot:
        return _CharacterMutationSnapshot(
            card=card,
            emotion_maps=await self._emotion_maps_for_role(card.name),
            runtime_bindings=await self._runtime_bindings_for_role(card.name),
            model_profile_id=await asyncio.to_thread(
                self._runtime.character_profile_settings_service.model_profile_id_for_role,
                card.name,
            ),
        )

    async def _raise_after_character_rollback(
        self,
        *,
        operation: str,
        snapshot: _CharacterMutationSnapshot,
        current_role_name: str | None,
        original_error: BaseException,
        mutation_journal: CharacterMutationJournal | None,
    ) -> None:
        try:
            await self._restore_character_mutation(
                snapshot,
                current_role_name=current_role_name,
            )
            if mutation_journal is not None:
                await asyncio.to_thread(mutation_journal.clear_rolled_back)
        except BaseException as rollback_error:
            raise CharacterMutationRollbackError(
                operation,
                original_error,
                rollback_error,
            ) from rollback_error
        raise original_error

    async def _restore_character_mutation(
        self,
        snapshot: _CharacterMutationSnapshot,
        *,
        current_role_name: str | None,
    ) -> None:
        if snapshot.card is None:
            if current_role_name is None:
                return
            current_card = await self._role_card_or_none(current_role_name)
            if current_card is not None:
                await self._runtime.role_service.delete_role(current_card.name)
            await asyncio.to_thread(
                self._runtime.character_profile_settings_service.clear_role,
                current_role_name,
            )
            await asyncio.to_thread(
                self._runtime.model_profile_service.clear_role_binding,
                current_role_name,
            )
            return

        original_card = snapshot.card
        role_restorer = getattr(
            self._runtime.role_service,
            "restore_character_mutation",
            None,
        )
        if callable(role_restorer) and current_role_name is not None:
            await role_restorer(original_card, current_role_name)
            if current_role_name != original_card.name:
                context = getattr(self._runtime, "context", None)
                memory_support = getattr(context, "memory_support", None)
                if memory_support is not None:
                    await memory_support.rename_character(
                        current_role_name,
                        original_card.name,
                        actor_user_id=context.owner_user_id,
                        reason="character mutation rolled back",
                    )
            await self._restore_deleted_character_settings(
                role_name=original_card.name,
                emotion_maps=snapshot.emotion_maps,
                runtime_bindings=snapshot.runtime_bindings,
                model_profile_id=snapshot.model_profile_id,
            )
            if (
                getattr(self._runtime, "session_service", None) is not None
                and getattr(self._runtime, "context", None) is not None
            ):
                profile_payload = await model_profiles_payload(self._runtime)
                await self._activate_binding_for_current_role(
                    original_card.name,
                    snapshot.model_profile_id,
                    profile_payload,
                )
            return

        current_card = (
            await self._role_card_or_none(current_role_name)
            if current_role_name is not None
            else None
        )
        if current_card is not None and current_card.name != original_card.name:
            await self._rename_character_transaction(
                current_card,
                requested_name=original_card.name,
                prompt=original_card.prompt,
                emotion_maps=snapshot.emotion_maps,
                runtime_bindings=snapshot.runtime_bindings,
                model_profile_id=snapshot.model_profile_id,
            )
        else:
            original_current = await self._role_card_or_none(original_card.name)
            if original_current is None:
                raise RuntimeError("Original Character is unavailable during rollback")
            await self._runtime.role_service.update_role(
                original_card.name,
                original_card.prompt,
            )

        await self._restore_deleted_character_settings(
            role_name=original_card.name,
            emotion_maps=snapshot.emotion_maps,
            runtime_bindings=snapshot.runtime_bindings,
            model_profile_id=snapshot.model_profile_id,
        )
        if (
            getattr(self._runtime, "session_service", None) is not None
            and getattr(self._runtime, "context", None) is not None
        ):
            profile_payload = await model_profiles_payload(self._runtime)
            await self._activate_binding_for_current_role(
                original_card.name,
                snapshot.model_profile_id,
                profile_payload,
            )

    async def _role_card_or_none(self, role_name: str | None) -> RoleCard | None:
        if role_name is None:
            return None
        try:
            return await self._runtime.role_service.get_role(role_name)
        except ValueError:
            return None

    async def _state(
        self,
        card: RoleCard,
        profile_payload: dict[str, Any],
    ) -> CharacterProfileState:
        return CharacterProfileState(
            card=card,
            profile_payload=profile_payload,
            emotion_maps=await self._emotion_maps_for_role(card.name),
            runtime_bindings=await self._runtime_bindings_for_role(card.name),
        )

    async def _set_or_clear_binding(
        self,
        role_name: str,
        model_profile_id: str | None,
    ) -> dict[str, Any]:
        normalized_profile_id = str(model_profile_id or "").strip()
        if not normalized_profile_id:
            return await self._clear_model_profile_binding(role_name)

        payload = await self._set_model_profile_binding(
            role_name,
            normalized_profile_id,
        )
        return await self._activate_binding_for_current_role(
            role_name,
            normalized_profile_id,
            payload,
        )

    async def _existing_model_profile_id(self, profile_id: str) -> str:
        normalized_id = str(profile_id or "").strip()
        if not normalized_id:
            return ""
        for service_name in (
            "llm_model_service",
            "voice_model_service",
            "live2d_model_service",
        ):
            service = getattr(self._runtime, service_name, None)
            getter = getattr(service, "get_runtime_profile", None)
            if getter is None:
                continue
            try:
                await asyncio.to_thread(getter, normalized_id)
                return normalized_id
            except ValueError:
                continue
        try:
            await asyncio.to_thread(
                self._runtime.model_profile_service.get_profile,
                normalized_id,
            )
        except ValueError:
            return ""
        return normalized_id

    async def _runtime_bindings_for_role(self, role_name: str) -> dict[str, str]:
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.runtime_bindings_for_role,
            role_name,
        )

    async def _set_runtime_bindings_from_payload(
        self,
        role_name: str,
        payload: dict[str, Any],
    ) -> dict[str, str]:
        updates: dict[str, str] = {}
        for field_name in (
            "llm_model_id",
            "voice_profile_id",
            "live2d_model_id",
            "default_channel_type",
            "default_channel_integration_id",
        ):
            if field_name not in payload:
                continue
            updates[field_name] = str(payload.get(field_name) or "").strip()

        for field_name in SPLIT_RUNTIME_PROFILE_FIELDS:
            if updates.get(field_name):
                await self._require_profile_for_field(
                    field_name,
                    updates[field_name],
                )

        if not updates:
            return await self._runtime_bindings_for_role(role_name)
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_runtime_bindings,
            role_name,
            updates,
        )

    async def _migrate_character_settings(
        self,
        *,
        old_role_name: str,
        new_role_name: str,
        emotion_maps: list[dict[str, str]],
        runtime_bindings: dict[str, str],
        model_profile_id: str,
    ) -> None:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_emotion_maps,
            new_role_name,
            emotion_maps,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_runtime_bindings,
            new_role_name,
            runtime_bindings,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_role,
            old_role_name,
        )
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_model_profile_binding,
            old_role_name,
        )
        await asyncio.to_thread(
            self._runtime.model_profile_service.clear_role_binding,
            old_role_name,
        )
        if model_profile_id:
            await self._set_or_clear_binding(
                new_role_name,
                model_profile_id,
            )

    async def _validate_runtime_bindings_payload(
        self,
        payload: dict[str, Any],
    ) -> None:
        if (
            not payload.get("clear_model_profile_binding")
            and "model_profile_id" in payload
        ):
            profile_id = str(payload.get("model_profile_id") or "").strip()
            if profile_id:
                await asyncio.to_thread(
                    self._runtime.model_profile_service.get_profile,
                    profile_id,
                )

        for field_name in SPLIT_RUNTIME_PROFILE_FIELDS:
            if field_name not in payload:
                continue
            profile_id = str(payload.get(field_name) or "").strip()
            if profile_id:
                await self._require_profile_for_field(field_name, profile_id)

    async def _require_profile_for_field(
        self,
        field_name: str,
        profile_id: str,
    ) -> None:
        normalized_id = str(profile_id or "").strip()
        service_names = {
            "llm_model_id": "llm_model_service",
            "voice_profile_id": "voice_model_service",
            "live2d_model_id": "live2d_model_service",
        }
        service_name = service_names.get(field_name)
        if service_name is None:
            raise ValueError(f"Unsupported Character binding field: {field_name}")
        service = getattr(self._runtime, service_name, None)
        getter = getattr(service, "get_runtime_profile", None)
        if getter is not None:
            await asyncio.to_thread(getter, normalized_id)
            return
        await asyncio.to_thread(
            self._runtime.model_profile_service.get_profile,
            normalized_id,
        )

    async def _activate_binding_for_current_role(
        self,
        role_name: str,
        profile_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        if self._runtime.session_service is None or self._runtime.context is None:
            return payload

        current_session = await self._runtime.session_service.load_current_session()
        current_role_name = await self._runtime.context.coordinator.current_role_name(
            current_session.name,
        )
        if current_role_name != role_name:
            return payload

        applied_payload = await apply_runtime_profile_for_role(
            self._runtime,
            role_name,
            preferred_profile_id=profile_id,
        )
        if profile_id and getattr(self._runtime, "llm_model_service", None) is not None:
            await asyncio.to_thread(
                self._runtime.llm_model_service.activate_model,
                profile_id,
            )
        return applied_payload or payload

    async def _emotion_maps_for_role(self, role_name: str) -> list[dict[str, str]]:
        return await asyncio.to_thread(
            self._runtime.character_profile_settings_service.emotion_maps_for_role,
            role_name,
        )

    async def _set_model_profile_binding(
        self,
        role_name: str,
        profile_id: str,
    ) -> dict[str, Any]:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.set_model_profile_binding,
            role_name,
            profile_id,
        )
        return await asyncio.to_thread(
            self._runtime.model_profile_service.set_role_binding,
            role_name,
            profile_id,
        )

    async def _clear_model_profile_binding(
        self,
        role_name: str,
    ) -> dict[str, Any]:
        await asyncio.to_thread(
            self._runtime.character_profile_settings_service.clear_model_profile_binding,
            role_name,
        )
        return await asyncio.to_thread(
            self._runtime.model_profile_service.clear_role_binding,
            role_name,
        )


def _snapshot_from_mutation_record(
    record: CharacterMutationRecord,
) -> _CharacterMutationSnapshot:
    card = None
    if record.original_role_name is not None and record.original_prompt is not None:
        card = RoleCard(
            name=record.original_role_name,
            prompt=record.original_prompt,
        )
    return _CharacterMutationSnapshot(
        card=card,
        emotion_maps=record.emotion_maps,
        runtime_bindings=record.runtime_bindings,
        model_profile_id=record.model_profile_id,
    )


def _normalized_character_mutation_target(role_name: str) -> str:
    raw_name = str(role_name or "").strip()
    if not raw_name:
        raise ValueError("Role name cannot be empty")
    if not normalize_name_token(raw_name):
        raise ValueError("Role name must contain letters, digits, hyphen, or underscore")
    normalized_name = normalize_role_name(raw_name)
    if normalized_name == DEFAULT_ROLE_NAME:
        raise ValueError("Default role card cannot be modified from the web console")
    return normalized_name
