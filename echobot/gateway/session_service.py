from __future__ import annotations

import asyncio
import inspect
import logging
import uuid
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime

from ..channels.types import ChannelAddress, DeliveryTarget
from ..concurrency import AsyncReentrantLock
from ..runtime.session_service import SessionLifecycleService
from ..runtime.sessions import SessionInfo, normalize_session_name
from ..session_metadata import ChannelBindingConflictError, matches_channel_binding
from .delivery import DeliveryStore
from .session_deletions import (
    SessionDeletionJournal,
    SessionDeletionPendingError,
)
from .route_sessions import (
    DeleteRouteSessionResult,
    RouteSessionStore,
    RouteSessionSummary,
)

logger = logging.getLogger(__name__)


class _ReplacementSessionNameCollision(RuntimeError):
    """Internal retry signal for an extremely unlikely generated-name collision."""


class GatewaySessionService:
    def __init__(
        self,
        session_service: SessionLifecycleService,
        *,
        route_session_store: RouteSessionStore,
        delivery_store: DeliveryStore | None = None,
        session_cleanup: Callable[[str], Awaitable[None] | None] | None = None,
        session_finalizer: Callable[[str], Awaitable[None] | None] | None = None,
        deletion_journal: SessionDeletionJournal | None = None,
        session_binding_lock: asyncio.Lock | AsyncReentrantLock | None = None,
    ) -> None:
        self._session_service = session_service
        self._route_session_store = route_session_store
        self._delivery_store = delivery_store
        self._session_cleanup = session_cleanup
        self._session_finalizer = session_finalizer
        self._deletion_journal = deletion_journal or SessionDeletionJournal(
            route_session_store.path.with_name("session_deletions.json"),
        )
        # Character binding mutations acquire this lock before their per-Session
        # locks. Gateway identity mutations must use the same order.
        self._session_binding_lock = session_binding_lock or AsyncReentrantLock()

    @asynccontextmanager
    async def _locked_session_names(self, *session_names: str):
        """Lock Session names in one stable order for every Gateway mutation."""
        normalized_names = sorted(
            {normalize_session_name(session_name) for session_name in session_names},
        )
        async with AsyncExitStack() as stack:
            for session_name in normalized_names:
                lock = await self._session_service.session_lock(session_name)
                await stack.enter_async_context(lock)
            yield normalized_names

    async def list_sessions(self):
        sessions = await self._session_service.list_sessions()
        pending_names = set(
            await asyncio.to_thread(self._deletion_journal.pending_names),
        )
        return [item for item in sessions if item.name not in pending_names]

    async def session_page(
        self, *, query: str, mode: str, page: int, page_size: int,
    ) -> tuple[list[SessionInfo], int, int]:
        # Exclude pending deletions during the query so a hidden row cannot
        # change the total, shift offsets or leave a gap in a page.
        pending = set(await asyncio.to_thread(self._deletion_journal.pending_names))
        return await self._session_service.session_page(
            query=query, mode=mode, page=page, page_size=page_size, excluded=pending,
        )

    async def session_stamp(self, name: str) -> tuple[int, ...] | None:
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            return await self._session_service.session_stamp(normalized_name)

    async def load_session(self, name: str):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            return await self._session_service.load_session(normalized_name)

    async def history_index(self, name: str, prefix_count: int | None):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            reader = getattr(self._session_service, "history_index", None)
            if reader is None:
                return None
            return await reader(normalized_name, prefix_count)

    async def history_slice(self, name: str, start: int, end: int):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            reader = getattr(self._session_service, "history_slice", None)
            if reader is None:
                return None
            return await reader(normalized_name, start, end)

    async def load_or_create_session(self, name: str):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            session = await self._session_service.load_or_create_session(normalized_name)
            await self._ensure_session_available(session.name)
            return session

    async def load_current_session(self):
        for _attempt in range(5):
            current_name, current_revision = (
                await self._session_service.get_current_session_pointer()
            )
            if current_name is None:
                available = await self.list_sessions()
                if not available:
                    try:
                        return await self.create_session("default")
                    except SessionDeletionPendingError:
                        return await self._create_collision_resistant_session()
                    except ValueError:
                        continue
                lock_names = [item.name for item in available]
            else:
                lock_names = [current_name]

            async with self._locked_session_names(*lock_names):
                refreshed_name, refreshed_revision = (
                    await self._session_service.get_current_session_pointer()
                )
                if current_name is not None:
                    if (
                        refreshed_name != current_name
                        or refreshed_revision != current_revision
                    ):
                        continue
                    await self._ensure_session_available(current_name)
                    try:
                        return await self._session_service.load_session(current_name)
                    except ValueError:
                        await self._session_service.compare_and_set_current_session(
                            current_name,
                            None,
                            expected_revision=current_revision,
                        )
                        continue

                if refreshed_name is not None:
                    continue
                available = await self.list_sessions()
                if not available:
                    continue
                candidate_name = available[0].name
                if candidate_name not in lock_names:
                    continue
                await self._ensure_session_available(candidate_name)
                session = await self._session_service.load_session(candidate_name)
                await self._session_service.set_current_session(candidate_name)
                return session
        raise RuntimeError("Could not resolve the current Session")

    async def get_current_session_name(self) -> str | None:
        return await self._session_service.get_current_session_name()

    async def get_current_session_pointer(self) -> tuple[str | None, int]:
        return await self._session_service.get_current_session_pointer()

    async def create_session(self, name: str | None = None):
        if name is None:
            return await self._create_collision_resistant_session()
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            session = await self._session_service.create_session(normalized_name)
            await self._ensure_session_available(session.name)
            return session

    async def update_session_metadata(self, name: str, update):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            return await self._session_service.update_session_metadata(
                normalized_name,
                update,
            )

    async def set_current_session(self, name: str) -> None:
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            await self._session_service.set_current_session(normalized_name)

    async def compare_and_set_current_session(
        self,
        expected_name: str,
        next_name: str | None,
        *,
        expected_revision: int | None = None,
    ) -> bool:
        normalized_expected_name = normalize_session_name(expected_name)
        normalized_next_name = (
            normalize_session_name(next_name) if next_name is not None else None
        )
        lock_names = [normalized_expected_name]
        if normalized_next_name is not None:
            lock_names.append(normalized_next_name)
        async with self._locked_session_names(*lock_names):
            await self._ensure_session_available(normalized_expected_name)
            if normalized_next_name is not None:
                await self._ensure_session_available(normalized_next_name)
            return await self._session_service.compare_and_set_current_session(
                normalized_expected_name,
                normalized_next_name,
                expected_revision=expected_revision,
            )

    async def session_lock(self, session_name: str):
        await self._ensure_session_available(session_name)
        return await self._session_service.session_lock(session_name)

    async def switch_session(self, name: str):
        normalized_name = normalize_session_name(name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            return await self._session_service.switch_session(normalized_name)

    async def rename_session(self, old_name: str, new_name: str):
        normalized_old_name = normalize_session_name(old_name)
        normalized_new_name = normalize_session_name(new_name)
        async with self._session_binding_lock:
            async with self._locked_session_names(
                normalized_old_name,
                normalized_new_name,
            ):
                await self._ensure_session_available(normalized_old_name)
                await self._ensure_session_available(normalized_new_name)
                if normalized_old_name == normalized_new_name:
                    return await self._session_service.rename_session(old_name, new_name)

                session = await self._session_service.rename_session(old_name, new_name)
                route_attempted = False
                route_result_known = False
                route_renamed = False
                delivery_attempted = False
                delivery_result_known = False
                delivery_renamed = False
                try:
                    route_attempted = True
                    route_renamed = await asyncio.to_thread(
                        self._route_session_store.replace_session_name,
                        normalized_old_name,
                        session.name,
                    )
                    route_result_known = True
                    if self._delivery_store is not None:
                        delivery_attempted = True
                        delivery_renamed = await asyncio.to_thread(
                            self._delivery_store.replace_session_name,
                            normalized_old_name,
                            session.name,
                        )
                        delivery_result_known = True
                except BaseException as original_error:
                    rollback_errors: list[BaseException] = []
                    if delivery_attempted and self._delivery_store is not None:
                        await self._rollback_session_rename(
                            self._delivery_store.replace_session_name,
                            session.name,
                            normalized_old_name,
                            must_restore=(
                                delivery_renamed or not delivery_result_known
                            ),
                            rollback_errors=rollback_errors,
                        )
                    if route_attempted:
                        await self._rollback_session_rename(
                            self._route_session_store.replace_session_name,
                            session.name,
                            normalized_old_name,
                            must_restore=route_renamed or not route_result_known,
                            rollback_errors=rollback_errors,
                        )
                    try:
                        await self._session_service.rename_session(
                            session.name,
                            normalized_old_name,
                        )
                    except BaseException as rollback_error:
                        rollback_errors.append(rollback_error)

                    if rollback_errors:
                        raise RuntimeError(
                            "Gateway Session rename failed and rollback was incomplete",
                        ) from original_error
                    raise
                return session

    @staticmethod
    async def _rollback_session_rename(
        replace_session_name: Callable[[str, str], bool],
        current_name: str,
        previous_name: str,
        *,
        must_restore: bool,
        rollback_errors: list[BaseException],
    ) -> None:
        try:
            restored = await asyncio.to_thread(
                replace_session_name,
                current_name,
                previous_name,
            )
            if must_restore and not restored:
                rollback_errors.append(
                    RuntimeError("Gateway Session rename rollback did not restore state"),
                )
        except BaseException as rollback_error:
            rollback_errors.append(rollback_error)

    async def delete_session(self, name: str) -> bool:
        normalized_name = normalize_session_name(name)
        async with self._session_binding_lock:
            for _attempt in range(3):
                replacement_name = self._replacement_session_name()
                async with self._locked_session_names(
                    normalized_name,
                    replacement_name,
                ):
                    pending = await self._journal_record(normalized_name)
                    started_deletion = pending is None
                    if pending is None:
                        try:
                            await self._session_service.load_session(normalized_name)
                        except ValueError:
                            return False
                        await asyncio.to_thread(
                            self._deletion_journal.begin,
                            normalized_name,
                        )
                    try:
                        await self._reconcile_deletion(
                            normalized_name,
                            replacement_name=replacement_name,
                            abandon_before_core_failure=started_deletion,
                        )
                    except _ReplacementSessionNameCollision:
                        continue
                    return True
        raise RuntimeError("Could not reserve a replacement Session name")

    async def reconcile_pending_deletions(self) -> None:
        """Resume durable deletions without allowing a pending name to reopen."""
        names = await asyncio.to_thread(self._deletion_journal.pending_names)
        for session_name in names:
            try:
                await self._reconcile_pending_deletion(session_name)
            except Exception:
                # The tombstone remains and all public Session entry points stay blocked.
                logger.warning("Session deletion reconciliation remains pending")

    async def _reconcile_deletion(
        self,
        session_name: str,
        *,
        route_cleanup: Callable[[str], Awaitable[None] | None] | None = None,
        replacement_name: str,
        abandon_before_core_failure: bool = False,
    ) -> None:
        normalized_name = normalize_session_name(session_name)
        record = await self._journal_record(normalized_name)
        if record is None:
            return

        if not record.core_deleted:
            try:
                await self._session_service.load_session(normalized_name)
            except ValueError:
                # A process can stop after primary Session data is removed but
                # before the callback has durably recorded that stage. Finish
                # the remaining core records without replaying pre-delete work.
                await self._ensure_replacement_before_core_deletion(
                    normalized_name,
                    replacement_name,
                )
                await self._session_service.purge_session(normalized_name)
                await asyncio.to_thread(
                    self._deletion_journal.mark_stage,
                    normalized_name,
                    "core_deleted",
                )
            else:
                try:
                    if self._session_cleanup is not None:
                        await self._run_session_cleanup(normalized_name)
                except BaseException:
                    if abandon_before_core_failure:
                        await asyncio.to_thread(
                            self._deletion_journal.abandon_before_core_deletion,
                            normalized_name,
                        )
                    raise

                await self._ensure_replacement_before_core_deletion(
                    normalized_name,
                    replacement_name,
                )
                try:
                    await self._session_service.purge_session(
                        normalized_name,
                        after_delete=self._mark_core_deleted_and_finalize,
                    )
                except BaseException:
                    raise

        record = await self._required_journal_record(normalized_name)
        if not record.runtime_finalized:
            await self._run_session_finalizer(normalized_name)
            await asyncio.to_thread(
                self._deletion_journal.mark_stage,
                normalized_name,
                "runtime_finalized",
            )

        record = await self._required_journal_record(normalized_name)
        if not record.routes_cleaned:
            callback = route_cleanup or self._remove_session_from_routes
            await self._run_session_callback(callback, normalized_name)
            await asyncio.to_thread(
                self._deletion_journal.mark_stage,
                normalized_name,
                "routes_cleaned",
            )

        record = await self._required_journal_record(normalized_name)
        if not record.delivery_cleaned:
            if self._delivery_store is not None:
                await asyncio.to_thread(
                    self._delivery_store.forget,
                    normalized_name,
                )
            await asyncio.to_thread(
                self._deletion_journal.mark_stage,
                normalized_name,
                "delivery_cleaned",
            )

        await asyncio.to_thread(
            self._deletion_journal.clear_completed,
            normalized_name,
        )

    async def _ensure_replacement_before_core_deletion(
        self,
        session_name: str,
        replacement_name: str,
    ) -> None:
        current_name = await self._session_service.get_current_session_name()
        if current_name != session_name:
            return
        sessions = await self._session_service.list_sessions()
        if any(item.name != session_name for item in sessions):
            return
        # SessionLifecycleService repairs an empty current store with "default".
        # Create a different replacement first so a pending default tombstone can
        # never be recreated by that repair path.
        try:
            await self._ensure_session_available(replacement_name)
            await self._session_service.create_session(replacement_name)
        except (SessionDeletionPendingError, ValueError) as exc:
            raise _ReplacementSessionNameCollision from exc

    async def _reconcile_pending_deletion(self, session_name: str) -> None:
        normalized_name = normalize_session_name(session_name)
        async with self._session_binding_lock:
            for _attempt in range(3):
                replacement_name = self._replacement_session_name()
                async with self._locked_session_names(
                    normalized_name,
                    replacement_name,
                ):
                    try:
                        await self._reconcile_deletion(
                            normalized_name,
                            replacement_name=replacement_name,
                        )
                    except _ReplacementSessionNameCollision:
                        continue
                    return
        raise RuntimeError("Could not reserve a replacement Session name")

    async def _create_collision_resistant_session(self):
        for _attempt in range(3):
            candidate = self._replacement_session_name()
            async with self._locked_session_names(candidate):
                try:
                    await self._ensure_session_available(candidate)
                    session = await self._session_service.create_session(candidate)
                except (SessionDeletionPendingError, ValueError):
                    continue
                await self._ensure_session_available(session.name)
                return session
        raise RuntimeError("Could not reserve a Session name")

    @staticmethod
    def _replacement_session_name() -> str:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        return f"session-{timestamp}-{uuid.uuid4().hex[:8]}"

    async def _mark_core_deleted_and_finalize(self, session_name: str) -> None:
        await asyncio.to_thread(
            self._deletion_journal.mark_stage,
            session_name,
            "core_deleted",
        )
        await self._run_session_finalizer(session_name)
        await asyncio.to_thread(
            self._deletion_journal.mark_stage,
            session_name,
            "runtime_finalized",
        )

    async def _remove_session_from_routes(self, session_name: str) -> None:
        await asyncio.to_thread(self._route_session_store.remove_session, session_name)

    async def _ensure_session_available(self, session_name: str) -> None:
        await asyncio.to_thread(self._deletion_journal.ensure_available, session_name)

    async def _journal_record(self, session_name: str):
        return await asyncio.to_thread(self._deletion_journal.get, session_name)

    async def _required_journal_record(self, session_name: str):
        record = await self._journal_record(session_name)
        if record is None:
            raise RuntimeError("Session deletion state is unavailable")
        return record

    async def current_route_session(self, route_key: str) -> RouteSessionSummary:
        return await asyncio.to_thread(
            self._route_session_store.get_current_session,
            route_key,
        )

    async def bound_session_for_channel(
        self,
        *,
        channel_type: str,
        channel_integration_id: str = "",
    ):
        sessions = await self.list_sessions()
        matches = []
        for item in sessions:
            try:
                session = await self.load_session(item.name)
            except ValueError:
                continue
            if matches_channel_binding(
                session.metadata,
                channel_type=channel_type,
                channel_integration_id=channel_integration_id,
            ):
                matches.append(session)
        if len(matches) > 1:
            names = ", ".join(sorted(session.name for session in matches))
            raise ChannelBindingConflictError(
                f"Channel binding resolved to multiple Sessions: {names}",
            )
        return matches[0] if matches else None

    async def list_route_sessions(self, route_key: str) -> list[RouteSessionSummary]:
        return await asyncio.to_thread(
            self._route_session_store.list_sessions,
            route_key,
        )

    async def create_route_session(
        self,
        route_key: str,
        *,
        title: str | None = None,
    ) -> RouteSessionSummary:
        return await asyncio.to_thread(
            self._route_session_store.create_session,
            route_key,
            title=title,
        )

    async def switch_route_session(
        self,
        route_key: str,
        index: int,
    ) -> RouteSessionSummary:
        return await asyncio.to_thread(
            self._route_session_store.switch_session,
            route_key,
            index,
        )

    async def rename_current_route_session(
        self,
        route_key: str,
        title: str,
    ) -> RouteSessionSummary:
        return await asyncio.to_thread(
            self._route_session_store.rename_current_session,
            route_key,
            title,
        )

    async def touch_route_session(
        self,
        route_key: str,
        session_name: str,
        *,
        updated_at: str | None = None,
    ) -> None:
        await asyncio.to_thread(
            self._route_session_store.touch_session,
            route_key,
            session_name,
            updated_at=updated_at,
        )

    async def delete_current_route_session(
        self,
        route_key: str,
    ) -> DeleteRouteSessionResult:
        async with self._session_binding_lock:
            current = await asyncio.to_thread(
                self._route_session_store.get_current_session,
                route_key,
            )
            result: DeleteRouteSessionResult | None = None

            async def remove_current_route(session_name: str) -> None:
                nonlocal result
                route_current = await asyncio.to_thread(
                    self._route_session_store.get_current_session,
                    route_key,
                )
                if route_current.session_name == session_name:
                    result = await asyncio.to_thread(
                        self._route_session_store.delete_current_session,
                        route_key,
                    )
                    return
                await self._remove_session_from_routes(session_name)
                replacement = await asyncio.to_thread(
                    self._route_session_store.get_current_session,
                    route_key,
                )
                result = DeleteRouteSessionResult(
                    deleted=current,
                    current=replacement,
                    created_replacement=False,
                )

            for _attempt in range(3):
                replacement_name = self._replacement_session_name()
                async with self._locked_session_names(
                    current.session_name,
                    replacement_name,
                ):
                    pending = await self._journal_record(current.session_name)
                    started_deletion = pending is None
                    if pending is None:
                        try:
                            await self._session_service.load_session(current.session_name)
                        except ValueError:
                            # A stale route can only be removed through the durable path.
                            await asyncio.to_thread(
                                self._deletion_journal.begin,
                                current.session_name,
                            )
                            await asyncio.to_thread(
                                self._deletion_journal.mark_stage,
                                current.session_name,
                                "core_deleted",
                            )
                        else:
                            await asyncio.to_thread(
                                self._deletion_journal.begin,
                                current.session_name,
                            )
                    try:
                        await self._reconcile_deletion(
                            current.session_name,
                            route_cleanup=remove_current_route,
                            replacement_name=replacement_name,
                            abandon_before_core_failure=started_deletion,
                        )
                    except _ReplacementSessionNameCollision:
                        continue
                    break
            else:
                raise RuntimeError("Could not reserve a replacement Session name")
            if result is None:
                replacement = await asyncio.to_thread(
                    self._route_session_store.get_current_session,
                    route_key,
                )
                result = DeleteRouteSessionResult(
                    deleted=current,
                    current=replacement,
                    created_replacement=False,
                )
            return result

    async def _run_session_cleanup(self, session_name: str) -> None:
        await self._run_session_callback(self._session_cleanup, session_name)

    async def _run_session_finalizer(self, session_name: str) -> None:
        await self._run_session_callback(self._session_finalizer, session_name)

    @staticmethod
    async def _run_session_callback(callback, session_name: str) -> None:
        if callback is None:
            return
        if inspect.iscoroutinefunction(callback):
            await callback(session_name)
            return
        result = await asyncio.to_thread(callback, session_name)
        if inspect.isawaitable(result):
            await result

    async def remember_delivery_target(
        self,
        session_name: str,
        address: ChannelAddress,
        metadata: dict[str, object] | None = None,
    ) -> None:
        if self._delivery_store is None:
            raise RuntimeError("Delivery store is not configured")
        normalized_name = normalize_session_name(session_name)
        async with self._locked_session_names(normalized_name):
            await self._ensure_session_available(normalized_name)
            await asyncio.to_thread(
                self._delivery_store.remember,
                normalized_name,
                address,
                metadata,
            )

    async def forget_delivery_target(self, session_name: str) -> None:
        if self._delivery_store is None:
            raise RuntimeError("Delivery store is not configured")
        await asyncio.to_thread(self._delivery_store.forget, session_name)

    async def get_session_target(self, session_name: str) -> DeliveryTarget | None:
        if self._delivery_store is None:
            return None
        return await asyncio.to_thread(
            self._delivery_store.get_session_target,
            session_name,
        )

    async def get_latest_target(self) -> DeliveryTarget | None:
        if self._delivery_store is None:
            return None
        return await asyncio.to_thread(self._delivery_store.get_latest_target)

    async def get_latest_session_name(self) -> str | None:
        if self._delivery_store is None:
            return None
        return await asyncio.to_thread(
            self._delivery_store.get_latest_session_name,
        )
