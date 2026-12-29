"""Small, per-user change cursors. No messages or attachments are cached here."""
from __future__ import annotations

import asyncio
import hashlib
import os
from collections import OrderedDict
from dataclasses import dataclass
from uuid import uuid4

from ...runtime.sessions import normalize_session_name
from ..mappers import message_model_from_message, session_detail_model_from_session
from ..schemas import SessionDetailModel, SessionHistoryPage, SessionSyncModel


@dataclass(frozen=True)
class Cursor:
    name: str
    count: int
    updated_at: str
    digest: bytes
    stamp: tuple[int, ...] | None
    # Indexed pages use separate proofs for the public header and stored rows.
    records_digest: bytes | None = None


class StalePage(ValueError):
    """The page belongs to an expired, replaced or different session."""


def _visible_window(messages, end: int, limit: int):
    # Raw offsets include system and tool records. Only visible turns consume a slot.
    rows = []
    for index in range(end - 1, -1, -1):
        message = messages[index]
        if message.role not in ("user", "assistant"):
            continue
        if len(rows) == limit:
            return rows[::-1], index + 1
        row = message_model_from_message(message, sanitize_user_content=True)
        rows.append(row.model_copy(update={"tool_calls": [], "tool_call_id": None}))
    return rows[::-1], 0


async def _indexed_window(service, name: str, end: int, limit: int):
    read = getattr(service, "history_slice", None)
    if read is None:
        return None
    rows = []
    while end:
        # Usually one block suffices for 60 visible turns and a look-behind row.
        start = max(0, end - max(64, limit + 1))
        messages = await read(name, start, end)
        if messages is None or len(messages) != end - start:
            return None
        # Scan until one more visible message proves there is a further page.
        part, offset = await asyncio.to_thread(
            _visible_window, messages, len(messages), limit - len(rows),
        )
        rows = part + rows
        if offset:
            return rows, start + offset
        end = start
    return rows, 0


def _snapshot(session, previous: Cursor | None):
    detail = session_detail_model_from_session(session)
    # A message count alone cannot distinguish compaction, edits or a replaced role.
    meta = detail.model_dump_json(exclude={"updated_at", "history"})
    digest = hashlib.sha256(meta.encode("utf-8"))
    prefix_matches = False
    for index, message in enumerate(detail.history):
        if previous and index == previous.count:
            prefix_matches = digest.digest() == previous.digest
        digest.update(b"\n")
        digest.update(message.model_dump_json().encode("utf-8"))
    return detail, digest.digest(), prefix_matches


async def _checked_index(service, name, stamp, previous: Cursor | None = None):
    """Require the same public settings and every old row before accepting an append."""
    read = getattr(service, "history_index", None)
    if read is None or stamp is None:
        return None
    index = await read(name, previous.count if previous else None)
    if index is None:
        return None
    _, digest, _ = await asyncio.to_thread(_snapshot, index.header, None)
    if previous and (previous.digest != digest or previous.records_digest != index.prefix_digest):
        return None
    current = Cursor(name, index.count, index.header.updated_at, digest, stamp, index.digest)
    return current, index.header


def sync_enabled() -> bool:
    return os.getenv("ECHOBOT_SESSION_SYNC", "1").lower() not in {"0", "false", "off"}


class SessionSync:
    def __init__(self):
        self._cursors: OrderedDict[str, Cursor] = OrderedDict()
        self._pages: OrderedDict[str, tuple[str, int]] = OrderedDict()

    def invalidate(self, name: str) -> None:
        name = normalize_session_name(name)
        for revision, cursor in list(self._cursors.items()):
            if cursor.name == name:
                del self._cursors[revision]

    def _remember(self, cursor: Cursor) -> str:
        revision = uuid4().hex
        self._cursors[revision] = cursor
        if len(self._cursors) > 256:
            self._cursors.popitem(last=False)
        return revision

    async def initial(self, session) -> tuple[SessionDetailModel, str]:
        # The initial response may predate a concurrent write. Verify on first poll.
        detail, digest, _ = await asyncio.to_thread(_snapshot, session, None)
        revision = self._remember(Cursor(
            detail.name, len(detail.history), detail.updated_at, digest, None,
        ))
        return detail, revision

    async def page(self, service, name: str, before: str, limit: int) -> SessionHistoryPage:
        name = normalize_session_name(name)
        revision, end = self._pages.get(before, ("", 0))
        cursor = self._cursors.get(revision)
        if before and (not cursor or cursor.name != name):
            raise StalePage()
        stamp = await service.session_stamp(name)
        if cursor and stamp and cursor.stamp and stamp[0] != cursor.stamp[0]:
            raise StalePage()
        if cursor and cursor.records_digest is not None and stamp is None:
            raise StalePage()
        # A legacy fallback cursor has no proof that raw positions are contiguous.
        if stamp is not None and (cursor is None or cursor.records_digest is not None):
            try:
                page = await self._indexed_page(service, name, stamp, cursor, revision, end, limit)
            except FileNotFoundError as exc:
                raise StalePage() from exc
            if page is not None:
                return page

        session = await service.load_session(name)
        if stamp != await service.session_stamp(name):
            raise StalePage()
        if before:
            if cursor.records_digest is None and (stamp is None or cursor.stamp != stamp):
                # A verified append leaves all older offsets valid.
                _, digest, append = await asyncio.to_thread(_snapshot, session, cursor)
                if digest != cursor.digest and not append:
                    raise StalePage()
        else:
            end = len(session.history)
            _, digest, _ = await asyncio.to_thread(_snapshot, session, None)
            cursor = Cursor(name, end, session.updated_at, digest, stamp)
            revision = self._remember(cursor)
        history, offset = await asyncio.to_thread(_visible_window, session.history, end, limit)
        return self._page_result(name, revision, cursor, history, offset)

    async def _indexed_page(self, service, name, stamp, cursor, revision, end, limit):
        if cursor is None:
            # A stable proof is reusable within this user's runtime. Never cache message bodies.
            cursor = next((
                item for item in reversed(self._cursors.values())
                if item.name == name and item.stamp == stamp and item.records_digest is not None
            ), None)
            if cursor is None:
                indexed = await _checked_index(service, name, stamp)
                if not indexed:
                    return None
                cursor, _ = indexed
            end = cursor.count
        elif stamp != cursor.stamp:
            if not await _checked_index(service, name, stamp, cursor):
                raise StalePage()

        window = await _indexed_window(service, name, end, limit)
        if window is None:
            return None
        if stamp != await service.session_stamp(name):
            raise StalePage()
        if not revision:
            revision = self._remember(cursor)
        return self._page_result(name, revision, cursor, *window)

    def _page_result(self, name: str, revision: str, cursor: Cursor, history, offset: int):
        if self._cursors.get(revision) is not cursor:
            raise StalePage()
        token = ""
        if offset:
            token = uuid4().hex
            self._pages[token] = revision, offset
            if len(self._pages) > 512:
                self._pages.popitem(last=False)
        return SessionHistoryPage(
            name=name, history=history, revision=revision, message_count=cursor.count,
            has_more=bool(token), before=token,
        )

    async def read(self, service, name: str, revision: str, count: int | None):
        name = normalize_session_name(name)
        previous = self._cursors.get(revision)
        if previous and (previous.name != name or previous.count != count):
            previous = None
        # Keep Gateway's per-session lock and pending-deletion checks on cache hits.
        before = await service.session_stamp(name)
        if previous and previous.stamp and before and previous.stamp[0] != before[0]:
            previous = None  # A deletion generation never spans two conversations.
        if previous and before is not None and before == previous.stamp:
            if revision in self._cursors:
                self._cursors.move_to_end(revision)
            return self._unchanged(previous, revision)
        if previous and previous.records_digest is not None:
            delta = await self._indexed_delta(service, name, before, previous, revision)
            if delta is not None:
                return delta
            # An unverified prefix cannot authorize a partial response.
            previous = None
        session = await service.load_session(name)
        after = await service.session_stamp(name)
        detail, digest, append = await asyncio.to_thread(_snapshot, session, previous)
        current = Cursor(
            name, len(detail.history), detail.updated_at, digest,
            after if before == after else None,
        )
        if previous and self._cursors.get(revision) is not previous:
            previous = None
            append = False
        if previous and digest == previous.digest and detail.updated_at == previous.updated_at:
            if revision in self._cursors:
                self._cursors[revision] = current
            return self._unchanged(current, revision)
        history = detail.history[previous.count:] if previous and append else detail.history
        return SessionSyncModel(
            **detail.model_dump(exclude={"history", "compressed_summary"}),
            compressed_summary="" if append else detail.compressed_summary,
            history=history,
            revision=self._remember(current),
            mode="append" if append else "replace",
            message_count=current.count,
        )

    async def _indexed_delta(self, service, name, stamp, previous, revision):
        try:
            checked = await _checked_index(service, name, stamp, previous)
            if not checked:
                return None
            current, session = checked
            if current.count == previous.count:
                if current.updated_at != previous.updated_at:
                    return None
                messages = []
            else:
                messages = await service.history_slice(name, previous.count, current.count)
                if messages is None or len(messages) != current.count - previous.count:
                    return None
        except FileNotFoundError:
            return None
        session.history = messages
        detail = await asyncio.to_thread(session_detail_model_from_session, session)
        if stamp != await service.session_stamp(name) or self._cursors.get(revision) is not previous:
            return None
        if not messages:
            self._cursors[revision] = current
            return self._unchanged(current, revision)
        return SessionSyncModel(
            **detail.model_dump(exclude={"history", "compressed_summary"}),
            compressed_summary="", history=detail.history, revision=self._remember(current),
            mode="append", message_count=current.count,
        )

    @staticmethod
    def _unchanged(cursor: Cursor, revision: str) -> SessionSyncModel:
        return SessionSyncModel(
            name=cursor.name, updated_at=cursor.updated_at, mode="unchanged",
            revision=revision, message_count=cursor.count, history=[],
        )


def session_sync(runtime) -> SessionSync:
    if getattr(runtime, "session_sync", None) is None:
        runtime.session_sync = SessionSync()
    return runtime.session_sync
