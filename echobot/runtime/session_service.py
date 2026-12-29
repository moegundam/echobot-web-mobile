from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from ..orchestration import ConversationCoordinator
from .sessions import ChatSession, SessionInfo, SessionStore, normalize_session_name


@dataclass(slots=True)
class _StoreRenameSnapshot:
    old_session: ChatSession | None
    current_session_name: str | None


class SessionLifecycleService:
    def __init__(
        self,
        session_store: SessionStore,
        agent_session_store: SessionStore | None = None,
        *,
        coordinator: ConversationCoordinator | None = None,
    ) -> None:
        self._session_store = session_store
        self._agent_session_store = agent_session_store
        self._coordinator = coordinator

    async def list_sessions(self) -> list[SessionInfo]:
        return await asyncio.to_thread(self._session_store.list_sessions)

    async def session_page(
        self, *, query: str, mode: str, page: int, page_size: int, excluded: set[str],
    ) -> tuple[list[SessionInfo], int, int]:
        return await asyncio.to_thread(
            self._session_store.session_page, query=query, mode=mode, page=page,
            page_size=page_size, excluded=excluded,
        )

    async def session_stamp(self, name: str) -> tuple[int, ...] | None:
        stamp = getattr(self._session_store, "session_stamp", None)
        if not stamp:
            return None
        deleted, generation = await self._session_deletion_state(name)
        value = await asyncio.to_thread(stamp, name)
        return None if deleted or value is None else (generation, *value)

    async def load_session(self, name: str) -> ChatSession:
        return await asyncio.to_thread(self._session_store.load_session, name)

    async def history_index(self, name: str, prefix_count: int | None):
        read = getattr(self._session_store, "history_index", None)
        if read is None:
            return None
        return await asyncio.to_thread(read, name, prefix_count)

    async def history_slice(self, name: str, start: int, end: int):
        read = getattr(self._session_store, "history_slice", None)
        if not read:
            return None
        return await asyncio.to_thread(read, name, start, end)

    async def load_or_create_session(self, name: str) -> ChatSession:
        session = await asyncio.to_thread(
            self._session_store.load_or_create_session,
            name,
        )
        await self._restore_session_state(session.name)
        return session

    async def load_current_session(self) -> ChatSession:
        return await asyncio.to_thread(self._session_store.load_current_session)

    async def get_current_session_name(self) -> str | None:
        return await asyncio.to_thread(self._session_store.get_current_session_name)

    async def get_current_session_pointer(self) -> tuple[str | None, int]:
        return await asyncio.to_thread(
            self._session_store.get_current_session_pointer,
        )

    async def create_session(self, name: str | None = None) -> ChatSession:
        session = await asyncio.to_thread(self._session_store.create_session, name)
        await self._restore_session_state(session.name)
        return session

    async def update_session_metadata(
        self,
        name: str,
        update: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ChatSession:
        normalized_name = normalize_session_name(name)
        lock = await self._session_mutation_lock(normalized_name)
        if lock is None:
            deleted, deletion_generation = await self._session_deletion_state(
                normalized_name,
            )
            if deleted:
                raise RuntimeError(f"Session is deleted: {normalized_name}")
            session = await self._update_session_metadata_unlocked(
                normalized_name,
                update,
            )
            await self._restore_session_state(
                session.name,
                expected_deletion_generation=deletion_generation,
            )
        else:
            async with lock:
                deleted, deletion_generation = await self._session_deletion_state(
                    normalized_name,
                )
                if deleted:
                    raise RuntimeError(f"Session is deleted: {normalized_name}")
                session = await self._update_session_metadata_unlocked(
                    normalized_name,
                    update,
                )
                await self._restore_session_state(
                    session.name,
                    expected_deletion_generation=deletion_generation,
                )
        return session

    async def _update_session_metadata_unlocked(
        self,
        name: str,
        update: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ChatSession:
        session = await asyncio.to_thread(self._session_store.load_session, name)
        session.metadata = update(dict(session.metadata or {}))
        await asyncio.to_thread(self._session_store.save_session, session)
        return session

    async def set_current_session(self, name: str) -> None:
        normalized_name = normalize_session_name(name)
        await asyncio.to_thread(
            self._session_store.set_current_session,
            normalized_name,
        )

    async def compare_and_set_current_session(
        self,
        expected_name: str,
        next_name: str | None,
        *,
        expected_revision: int | None = None,
    ) -> bool:
        return await asyncio.to_thread(
            self._session_store.compare_and_set_current_session,
            expected_name,
            next_name,
            expected_revision=expected_revision,
        )

    async def switch_session(self, name: str) -> ChatSession:
        normalized_name = normalize_session_name(name)
        lock = await self._session_mutation_lock(normalized_name)
        if lock is None:
            return await self._switch_session_unlocked(normalized_name)
        async with lock:
            return await self._switch_session_unlocked(normalized_name)

    async def _switch_session_unlocked(self, session_name: str) -> ChatSession:
        deleted, deletion_generation = await self._session_deletion_state(session_name)
        if deleted:
            raise RuntimeError(f"Session is deleted: {session_name}")
        session = await self.load_session(session_name)
        deleted, current_generation = await self._session_deletion_state(session_name)
        if deleted or current_generation != deletion_generation:
            raise RuntimeError(f"Session is deleted: {session_name}")
        await self.set_current_session(session.name)
        await self._restore_session_state(
            session.name,
            expected_deletion_generation=deletion_generation,
        )
        return session

    async def session_lock(self, session_name: str):
        lock = await self._session_mutation_lock(normalize_session_name(session_name))
        if lock is None:
            raise RuntimeError("Session coordinator is not configured")
        return lock

    async def rename_session(self, old_name: str, new_name: str) -> ChatSession:
        normalized_old_name = normalize_session_name(old_name)
        normalized_new_name = normalize_session_name(new_name)

        deletion_generation = await self._mark_session_deleted_for_rename(
            normalized_old_name,
            normalized_new_name,
        )
        try:
            await self._cancel_session_jobs(normalized_old_name)
        except BaseException:
            await self._restore_session_state(
                normalized_old_name,
                expected_deletion_generation=deletion_generation,
            )
            raise
        lock = await self._session_mutation_lock(normalized_old_name)
        if lock is None:
            try:
                session = await self._rename_session_unlocked(
                    normalized_old_name,
                    normalized_new_name,
                )
            except BaseException:
                await self._restore_session_state(
                    normalized_old_name,
                    expected_deletion_generation=deletion_generation,
                )
                raise
        else:
            async with lock:
                try:
                    session = await self._rename_session_unlocked(
                        normalized_old_name,
                        normalized_new_name,
                    )
                except BaseException:
                    await self._restore_session_state(
                        normalized_old_name,
                        expected_deletion_generation=deletion_generation,
                    )
                    raise
        await self._restore_session_state(session.name)
        return session

    async def _mark_session_deleted_for_rename(
        self,
        old_name: str,
        new_name: str,
    ) -> int | None:
        if old_name == new_name or self._coordinator is None:
            return None
        return await self._coordinator.mark_session_deleted(old_name)

    async def _rename_session_unlocked(
        self,
        old_name: str,
        new_name: str,
    ) -> ChatSession:
        return await asyncio.to_thread(
            self._rename_session_records_sync,
            old_name,
            new_name,
        )

    def _rename_session_records_sync(
        self,
        old_name: str,
        new_name: str,
    ) -> ChatSession:
        primary_snapshot = self._capture_store_rename_snapshot(
            self._session_store,
            old_name,
            new_name,
            source_required=True,
        )
        if old_name == new_name:
            if primary_snapshot.old_session is None:
                raise ValueError(f"Session not found: {old_name}")
            return primary_snapshot.old_session

        agent_snapshot = None
        if self._agent_session_store is not None:
            agent_snapshot = self._capture_store_rename_snapshot(
                self._agent_session_store,
                old_name,
                new_name,
                source_required=False,
            )

        try:
            session = self._session_store.rename_session(old_name, new_name)
            if (
                self._agent_session_store is not None
                and agent_snapshot is not None
                and agent_snapshot.old_session is not None
            ):
                self._agent_session_store.rename_session(old_name, new_name)
            return session
        except BaseException as original_error:
            rollback_errors: list[BaseException] = []
            if self._agent_session_store is not None and agent_snapshot is not None:
                self._restore_store_rename_snapshot(
                    self._agent_session_store,
                    old_name,
                    new_name,
                    agent_snapshot,
                    rollback_errors=rollback_errors,
                )
            self._restore_store_rename_snapshot(
                self._session_store,
                old_name,
                new_name,
                primary_snapshot,
                rollback_errors=rollback_errors,
            )
            if rollback_errors:
                raise RuntimeError(
                    "Session rename failed and rollback was incomplete",
                ) from original_error
            raise

    @staticmethod
    def _capture_store_rename_snapshot(
        store: SessionStore,
        old_name: str,
        new_name: str,
        *,
        source_required: bool,
    ) -> _StoreRenameSnapshot:
        try:
            old_session = deepcopy(store.load_session(old_name))
        except ValueError:
            old_session = None
        if source_required and old_session is None:
            raise ValueError(f"Session not found: {old_name}")
        if store.has_session(new_name):
            raise ValueError(f"Session already exists: {new_name}")
        return _StoreRenameSnapshot(
            old_session=old_session,
            current_session_name=store.get_current_session_name(),
        )

    @staticmethod
    def _restore_store_rename_snapshot(
        store: SessionStore,
        old_name: str,
        new_name: str,
        snapshot: _StoreRenameSnapshot,
        *,
        rollback_errors: list[BaseException],
    ) -> None:
        try:
            if store.has_session(new_name):
                store.delete_session(new_name)
            if snapshot.old_session is not None:
                restored = deepcopy(snapshot.old_session)
                restored.name = old_name
                store.save_session(restored)
            current_name = snapshot.current_session_name
            if current_name is not None and store.has_session(current_name):
                store.set_current_session(current_name)
        except BaseException as rollback_error:
            rollback_errors.append(rollback_error)

    async def delete_session(
        self,
        name: str,
        *,
        before_delete: Callable[[str], Awaitable[None]] | None = None,
        after_delete: Callable[[str], Awaitable[None]] | None = None,
    ) -> bool:
        normalized_name = normalize_session_name(name)
        try:
            await self.load_session(normalized_name)
        except ValueError:
            return False

        await self.purge_session(
            normalized_name,
            before_delete=before_delete,
            after_delete=after_delete,
        )
        return True

    async def purge_session(
        self,
        name: str,
        *,
        before_delete: Callable[[str], Awaitable[None]] | None = None,
        after_delete: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        normalized_name = normalize_session_name(name)
        await self._delete_session_records(
            normalized_name,
            before_delete=before_delete,
            after_delete=after_delete,
        )

    async def _delete_session_records(
        self,
        session_name: str,
        *,
        before_delete: Callable[[str], Awaitable[None]] | None,
        after_delete: Callable[[str], Awaitable[None]] | None,
    ) -> None:
        deletion_generation = await self._mark_session_deleted(session_name)
        try:
            await self._cancel_session_jobs(session_name)
        except BaseException:
            await self._restore_session_state(
                session_name,
                expected_deletion_generation=deletion_generation,
            )
            raise
        lock = await self._session_mutation_lock(session_name)
        if lock is None:
            try:
                if before_delete is not None:
                    await before_delete(session_name)
                current_name = await self._delete_session_records_unlocked(session_name)
            except BaseException:
                await self._restore_session_state(
                    session_name,
                    expected_deletion_generation=deletion_generation,
                )
                raise
            await self._finalize_deleted_session_records(
                session_name,
                current_name=current_name,
                after_delete=after_delete,
                lock_held=False,
            )
        else:
            async with lock:
                try:
                    if before_delete is not None:
                        await before_delete(session_name)
                    current_name = await self._delete_session_records_unlocked(
                        session_name,
                    )
                except BaseException:
                    await self._restore_session_state(
                        session_name,
                        expected_deletion_generation=deletion_generation,
                    )
                    raise
                await self._finalize_deleted_session_records(
                    session_name,
                    current_name=current_name,
                    after_delete=after_delete,
                    lock_held=True,
                )

    async def _finalize_deleted_session_records(
        self,
        session_name: str,
        *,
        current_name: str | None,
        after_delete: Callable[[str], Awaitable[None]] | None,
        lock_held: bool,
    ) -> None:
        if current_name == session_name:
            replacement = await asyncio.to_thread(
                self._session_store.repair_current_session_after_deletion,
                session_name,
            )
            if replacement is not None:
                if lock_held:
                    await self._restore_session_state(replacement.name)
                else:
                    await self._restore_existing_session_state(replacement.name)

        if after_delete is not None:
            await after_delete(session_name)

    async def _mark_session_deleted(self, session_name: str) -> int | None:
        if self._coordinator is None:
            return None
        return await self._coordinator.mark_session_deleted(session_name)

    async def _delete_session_records_unlocked(self, session_name: str) -> str | None:
        current_name = await asyncio.to_thread(
            self._session_store.get_current_session_name,
        )
        await asyncio.to_thread(self._session_store.delete_session, session_name)
        if self._agent_session_store is not None:
            await asyncio.to_thread(
                self._agent_session_store.delete_session,
                session_name,
            )
        return current_name

    async def _cancel_session_jobs(self, session_name: str) -> None:
        if self._coordinator is None:
            return
        await self._coordinator.cancel_jobs_for_session(session_name)

    async def _restore_session_state(
        self,
        session_name: str,
        *,
        expected_deletion_generation: int | None = None,
    ) -> None:
        if self._coordinator is None:
            return
        if expected_deletion_generation is None:
            await self._coordinator.restore_session(session_name)
            return
        await self._coordinator.restore_session(
            session_name,
            expected_deletion_generation=expected_deletion_generation,
        )

    async def _session_deletion_state(self, session_name: str) -> tuple[bool, int]:
        if self._coordinator is None:
            return False, 0
        state_reader = getattr(self._coordinator, "session_deletion_state", None)
        if state_reader is None:
            return False, 0
        return await state_reader(session_name)

    async def _restore_existing_session_state(self, session_name: str) -> None:
        lock = await self._session_mutation_lock(session_name)
        if lock is None:
            try:
                await asyncio.to_thread(self._session_store.load_session, session_name)
            except ValueError:
                return
            await self._restore_session_state(session_name)
            return

        async with lock:
            try:
                await asyncio.to_thread(self._session_store.load_session, session_name)
            except ValueError:
                return
            await self._restore_session_state(session_name)

    async def _session_mutation_lock(self, session_name: str):
        if self._coordinator is None:
            return None
        return await self._coordinator.session_lock(session_name)


SessionService = SessionLifecycleService
