from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ...atomic_files import atomic_write_text, durable_unlink
from ...naming import normalize_name_token
from ...orchestration import (
    DEFAULT_ROLE_NAME,
    RoleCard,
    RoleCardRegistry,
    normalize_role_name,
    role_name_from_metadata,
    set_role_name,
)
from ...concurrency import AsyncReentrantLock


class RoleSessionService(Protocol):
    async def list_sessions(self): ...

    async def load_session(self, name: str): ...

    async def update_session_metadata(self, name: str, update): ...

    async def session_lock(self, session_name: str): ...


@dataclass(slots=True)
class _RoleFileSnapshot:
    path: Path
    content: bytes
    mode: int


@dataclass(slots=True)
class _SessionMetadataSnapshot:
    session_name: str
    metadata: dict[str, object]


class RoleMutationRollbackError(RuntimeError):
    """Preserve a failed role operation and every failed compensation."""

    def __init__(
        self,
        operation: str,
        original_error: BaseException,
        rollback_errors: list[BaseException],
    ) -> None:
        self.operation = operation
        self.original_error = original_error
        self.rollback_errors = tuple(rollback_errors)
        details = "; ".join(
            f"{type(error).__name__}: {error}"
            for error in rollback_errors
        )
        super().__init__(
            f"Role {operation} failed and rollback was incomplete: {details}",
        )


class RoleService:
    def __init__(
        self,
        role_registry: RoleCardRegistry,
        session_service: RoleSessionService,
        *,
        binding_lock: asyncio.Lock | AsyncReentrantLock | None = None,
    ) -> None:
        self._role_registry = role_registry
        self._session_service = session_service
        self._lock = asyncio.Lock()
        self._binding_lock = binding_lock or AsyncReentrantLock()

    async def list_roles(self) -> list[RoleCard]:
        return await asyncio.to_thread(self._role_registry.cards)

    async def get_role(self, role_name: str) -> RoleCard:
        normalized_name = _validate_role_name(role_name)
        return await asyncio.to_thread(self._role_registry.require, normalized_name)

    async def create_role(self, name: str, prompt: str) -> RoleCard:
        normalized_name = _validate_role_name(name)
        _ensure_custom_role_name(normalized_name)
        normalized_prompt = _validate_role_prompt(prompt)

        async with self._binding_lock:
            async with self._lock:
                existing_card = await asyncio.to_thread(
                    self._role_registry.get,
                    normalized_name,
                )
                if existing_card is not None:
                    raise ValueError(f"Role already exists: {normalized_name}")
                return await asyncio.to_thread(
                    self._write_role_card_sync,
                    normalized_name,
                    normalized_prompt,
                )

    async def update_role(self, role_name: str, prompt: str) -> RoleCard:
        normalized_name = _validate_role_name(role_name)
        _ensure_custom_role_name(normalized_name)
        normalized_prompt = _validate_role_prompt(prompt)

        async with self._binding_lock:
            async with self._lock:
                await asyncio.to_thread(self._role_registry.require, normalized_name)
                return await asyncio.to_thread(
                    self._write_role_card_sync,
                    normalized_name,
                    normalized_prompt,
                )

    async def rename_role(
        self,
        old_name: str,
        new_name: str,
        *,
        prompt: str | None = None,
    ) -> RoleCard:
        normalized_old_name = _validate_role_name(old_name)
        normalized_new_name = _validate_role_name(new_name)
        _ensure_custom_role_name(normalized_old_name)
        _ensure_custom_role_name(normalized_new_name)

        async with self._binding_lock:
            async with self._lock:
                old_card = await asyncio.to_thread(
                    self._role_registry.require,
                    normalized_old_name,
                )
                if normalized_old_name == normalized_new_name:
                    next_prompt = (
                        _validate_role_prompt(prompt)
                        if prompt is not None
                        else old_card.prompt
                    )
                    return await asyncio.to_thread(
                        self._write_role_card_sync,
                        normalized_old_name,
                        next_prompt,
                    )

                existing_card = await asyncio.to_thread(
                    self._role_registry.get,
                    normalized_new_name,
                )
                if existing_card is not None:
                    raise ValueError(f"Role already exists: {normalized_new_name}")

                next_prompt = (
                    _validate_role_prompt(prompt)
                    if prompt is not None
                    else old_card.prompt
                )
                return await self._rename_role_transaction(
                    normalized_old_name,
                    normalized_new_name,
                    next_prompt,
                )

    async def delete_role(self, role_name: str) -> str:
        normalized_name = _validate_role_name(role_name)
        _ensure_custom_role_name(normalized_name)

        async with self._binding_lock:
            async with self._lock:
                await asyncio.to_thread(self._role_registry.require, normalized_name)
                await self._delete_role_transaction(
                    normalized_name,
                )
                return normalized_name

    async def restore_character_mutation(
        self,
        original_card: RoleCard,
        target_role_name: str,
    ) -> RoleCard:
        """Restore a role and affected session bindings after an interrupted mutation."""

        original_name = _validate_role_name(original_card.name)
        target_name = _validate_role_name(target_role_name)
        original_prompt = _validate_role_prompt(original_card.prompt)
        _ensure_custom_role_name(original_name)
        _ensure_custom_role_name(target_name)

        async with self._binding_lock:
            async with self._lock:
                session_names = (
                    await self._session_names_using_role(target_name)
                    if target_name != original_name
                    else []
                )
                async with AsyncExitStack() as locks:
                    await self._acquire_session_locks(locks, session_names)
                    role_files = await asyncio.to_thread(
                        self._snapshot_role_files_sync,
                        original_name,
                        target_name,
                    )
                    touched_sessions: list[_SessionMetadataSnapshot] = []
                    try:
                        await asyncio.to_thread(
                            self._write_role_card_sync,
                            original_name,
                            original_prompt,
                        )
                        if target_name != original_name:
                            await self._replace_session_roles(
                                session_names,
                                old_role_name=target_name,
                                new_role_name=original_name,
                                touched_sessions=touched_sessions,
                            )
                            await asyncio.to_thread(
                                self._delete_role_files_sync,
                                target_name,
                            )
                        return await asyncio.to_thread(
                            self._role_registry.require,
                            original_name,
                        )
                    except BaseException as original_error:
                        rollback_errors = await self._rollback_session_roles(
                            touched_sessions,
                            expected_role_name=original_name,
                        )
                        try:
                            await asyncio.to_thread(
                                self._restore_role_files_sync,
                                role_names=(original_name, target_name),
                                snapshots=role_files,
                            )
                        except Exception as error:
                            rollback_errors.append(error)
                        if rollback_errors:
                            _raise_role_mutation_rollback(
                                "mutation recovery",
                                original_error,
                                rollback_errors,
                            )
                        raise

    def _write_role_card_sync(self, role_name: str, prompt: str) -> RoleCard:
        target_path = self._role_registry.managed_role_path(role_name)
        previous_content = (
            target_path.read_text(encoding="utf-8")
            if target_path.exists()
            else None
        )
        previous_mode = (
            target_path.stat().st_mode & 0o777
            if target_path.exists()
            else 0o600
        )
        try:
            atomic_write_text(
                target_path,
                prompt.rstrip() + "\n",
                mode=previous_mode,
            )
            self._role_registry.reload()
            return self._role_registry.require(role_name)
        except BaseException as original_error:
            try:
                if previous_content is None:
                    durable_unlink(target_path)
                else:
                    atomic_write_text(
                        target_path,
                        previous_content,
                        mode=previous_mode,
                    )
                self._role_registry.reload()
            except BaseException as rollback_error:
                _raise_role_mutation_rollback(
                    "write",
                    original_error,
                    [rollback_error],
                )
            raise original_error

    def _delete_role_files_sync(self, role_name: str) -> bool:
        matched_paths = self._role_registry.role_file_paths(role_name)
        deleted = False
        for file_path in matched_paths:
            if not file_path.exists():
                continue
            durable_unlink(file_path)
            deleted = True
        self._role_registry.reload()
        return deleted

    async def _rename_role_transaction(
        self,
        old_name: str,
        new_name: str,
        prompt: str,
    ) -> RoleCard:
        session_names = await self._session_names_using_role(old_name)
        async with AsyncExitStack() as locks:
            await self._acquire_session_locks(locks, session_names)
            old_role_files = await asyncio.to_thread(
                self._snapshot_role_files_sync,
                old_name,
            )
            new_role_files = await asyncio.to_thread(
                self._snapshot_role_files_sync,
                new_name,
            )
            touched_sessions: list[_SessionMetadataSnapshot] = []

            try:
                await asyncio.to_thread(self._write_role_card_sync, new_name, prompt)
                await self._replace_session_roles(
                    session_names,
                    old_role_name=old_name,
                    new_role_name=new_name,
                    touched_sessions=touched_sessions,
                )
                deleted = await asyncio.to_thread(
                    self._delete_role_files_sync,
                    old_name,
                )
                if not deleted:
                    raise ValueError(f"Role file not found: {old_name}")
                return await asyncio.to_thread(self._role_registry.require, new_name)
            except BaseException as original_error:
                rollback_errors = await self._rollback_session_roles(
                    touched_sessions,
                    expected_role_name=new_name,
                )
                try:
                    await asyncio.to_thread(
                        self._restore_role_files_sync,
                        role_names=(old_name, new_name),
                        snapshots=[*old_role_files, *new_role_files],
                    )
                except Exception as error:
                    rollback_errors.append(error)
                if rollback_errors:
                    _raise_role_mutation_rollback(
                        "rename",
                        original_error,
                        rollback_errors,
                    )
                raise

    async def _delete_role_transaction(self, role_name: str) -> None:
        session_names = await self._session_names_using_role(role_name)
        async with AsyncExitStack() as locks:
            await self._acquire_session_locks(locks, session_names)
            role_files = await asyncio.to_thread(
                self._snapshot_role_files_sync,
                role_name,
            )
            touched_sessions: list[_SessionMetadataSnapshot] = []
            try:
                await self._replace_session_roles(
                    session_names,
                    old_role_name=role_name,
                    new_role_name=DEFAULT_ROLE_NAME,
                    touched_sessions=touched_sessions,
                )
                deleted = await asyncio.to_thread(
                    self._delete_role_files_sync,
                    role_name,
                )
                if not deleted:
                    raise ValueError(f"Role file not found: {role_name}")
            except BaseException as original_error:
                rollback_errors = await self._rollback_session_roles(
                    touched_sessions,
                    expected_role_name=DEFAULT_ROLE_NAME,
                )
                try:
                    await asyncio.to_thread(
                        self._restore_role_files_sync,
                        role_names=(role_name,),
                        snapshots=role_files,
                    )
                except Exception as error:
                    rollback_errors.append(error)
                if rollback_errors:
                    _raise_role_mutation_rollback(
                        "delete",
                        original_error,
                        rollback_errors,
                    )
                raise

    def _snapshot_role_files_sync(self, *role_names: str) -> list[_RoleFileSnapshot]:
        snapshots: list[_RoleFileSnapshot] = []
        seen_paths: set[Path] = set()
        for role_name in role_names:
            for file_path in self._role_registry.role_file_paths(role_name):
                if file_path in seen_paths or not file_path.exists():
                    continue
                seen_paths.add(file_path)
                snapshots.append(
                    _RoleFileSnapshot(
                        path=file_path,
                        content=file_path.read_bytes(),
                        mode=file_path.stat().st_mode & 0o777,
                    )
                )
        return snapshots

    def _restore_role_files_sync(
        self,
        *,
        role_names: tuple[str, ...],
        snapshots: list[_RoleFileSnapshot],
    ) -> None:
        snapshots_by_path = {snapshot.path: snapshot for snapshot in snapshots}
        candidate_paths: set[Path] = set()
        for role_name in role_names:
            candidate_paths.update(self._role_registry.role_file_paths(role_name))
            candidate_paths.add(self._role_registry.managed_role_path(role_name))
        for file_path in candidate_paths:
            if file_path in snapshots_by_path:
                continue
            if file_path.exists():
                durable_unlink(file_path)
        for snapshot in snapshots_by_path.values():
            atomic_write_text(
                snapshot.path,
                snapshot.content.decode("utf-8"),
                mode=snapshot.mode,
            )
        self._role_registry.reload()

    async def _session_names_using_role(self, role_name: str) -> list[str]:
        names: list[str] = []
        for session_info in await self._session_service.list_sessions():
            try:
                session = await self._session_service.load_session(session_info.name)
            except ValueError:
                continue
            if role_name_from_metadata(session.metadata) == role_name:
                names.append(session.name)
        return sorted(set(names))

    async def _acquire_session_locks(
        self,
        stack: AsyncExitStack,
        session_names: list[str],
    ) -> None:
        for session_name in session_names:
            lock = await self._session_service.session_lock(session_name)
            await stack.enter_async_context(lock)

    async def _replace_session_roles(
        self,
        session_names: list[str],
        *,
        old_role_name: str,
        new_role_name: str,
        touched_sessions: list[_SessionMetadataSnapshot],
    ) -> None:
        for session_name in session_names:
            original_metadata: dict[str, object] | None = None

            def replace_role(metadata):
                nonlocal original_metadata
                if role_name_from_metadata(metadata) != old_role_name:
                    return metadata
                original_metadata = deepcopy(metadata)
                return set_role_name(metadata, new_role_name)

            try:
                await self._session_service.update_session_metadata(
                    session_name,
                    replace_role,
                )
            except (ValueError, RuntimeError) as error:
                if _session_is_gone(error):
                    continue
                raise
            if original_metadata is not None:
                touched_sessions.append(
                    _SessionMetadataSnapshot(
                        session_name=session_name,
                        metadata=original_metadata,
                    )
                )

    async def _rollback_session_roles(
        self,
        snapshots: list[_SessionMetadataSnapshot],
        *,
        expected_role_name: str,
    ) -> list[Exception]:
        errors: list[Exception] = []
        for snapshot in reversed(snapshots):
            def restore_role(metadata):
                if role_name_from_metadata(metadata) != expected_role_name:
                    raise RuntimeError("Session role changed during rollback")
                return deepcopy(snapshot.metadata)

            try:
                await self._session_service.update_session_metadata(
                    snapshot.session_name,
                    restore_role,
                )
            except (ValueError, RuntimeError) as error:
                if _session_is_gone(error):
                    continue
                errors.append(error)
            except Exception as error:
                errors.append(error)
        return errors


def _raise_role_mutation_rollback(
    operation: str,
    original_error: BaseException,
    rollback_errors: list[BaseException],
) -> None:
    rollback_group = BaseExceptionGroup(
        f"Role {operation} rollback failures",
        rollback_errors,
    )
    raise RoleMutationRollbackError(
        operation,
        original_error,
        rollback_errors,
    ) from rollback_group


def _validate_role_name(role_name: str) -> str:
    raw_name = str(role_name or "").strip()
    if not raw_name:
        raise ValueError("Role name cannot be empty")
    if not normalize_name_token(raw_name):
        raise ValueError("Role name must contain letters, digits, hyphen, or underscore")
    normalized_name = normalize_role_name(raw_name)
    return normalized_name


def _ensure_custom_role_name(role_name: str) -> None:
    if role_name == DEFAULT_ROLE_NAME:
        raise ValueError("Default role card cannot be modified from the web console")


def _validate_role_prompt(prompt: str) -> str:
    normalized_prompt = str(prompt or "").strip()
    if not normalized_prompt:
        raise ValueError("Role card content cannot be empty")
    return normalized_prompt


def _session_is_gone(error: BaseException) -> bool:
    return isinstance(error, ValueError) or str(error).startswith("Session is deleted:")
