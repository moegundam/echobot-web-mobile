from __future__ import annotations

import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

import pytest

from echobot.memory import (
    MemoryConflictError,
    MemoryScopeContext,
    ScopedMemoryService,
)
from echobot.memory.repository import SQLiteMemoryRepository, _SQLiteTransaction


class MutableClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


@pytest.fixture
def clock() -> MutableClock:
    return MutableClock(datetime(2026, 8, 3, 8, 0, tzinfo=UTC))


@pytest.fixture
def service(tmp_path, clock: MutableClock) -> ScopedMemoryService:
    return ScopedMemoryService(
        tmp_path / "memory" / "catalog.sqlite3",
        owner_user_id="owner-a",
        clock=clock,
    )


def _accepted_memory(
    service: ScopedMemoryService,
    *,
    scope_kind: str,
    scope_key: str,
    content: str,
    source_ref: str,
):
    return service.create(
        content=content,
        scope_kind=scope_kind,
        scope_key=scope_key,
        source_kind="manual",
        source_ref=source_ref,
        source_session_name="session-a",
        source_character_name="character-a",
        actor_user_id="owner-a",
        review_status="accepted",
    )


def test_search_orders_session_character_then_user_scope(
    service: ScopedMemoryService,
) -> None:
    user_entry = _accepted_memory(
        service,
        scope_kind="user",
        scope_key="owner-a",
        content="Timezone preference is Asia/Taipei.",
        source_ref="user-setting",
    )
    character_entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Timezone should be spoken in a concise style.",
        source_ref="character-setting",
    )
    session_entry = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Timezone was confirmed for this session.",
        source_ref="run-1",
    )

    results = service.search(
        "timezone",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-a",
            character_name="character-a",
            run_id="run-2",
        ),
    )

    assert [entry.memory_id for entry in results] == [
        session_entry.memory_id,
        character_entry.memory_id,
        user_entry.memory_id,
    ]


def test_search_excludes_other_session_and_character_scopes(
    service: ScopedMemoryService,
) -> None:
    visible = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Visible project codename is Mercury.",
        source_ref="run-visible",
    )
    _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-b",
        content="Hidden project codename is Mercury.",
        source_ref="run-hidden-session",
    )
    _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-b",
        content="Hidden character codename is Mercury.",
        source_ref="run-hidden-character",
    )

    results = service.search(
        "Mercury",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-a",
            character_name="character-a",
        ),
    )

    assert [entry.memory_id for entry in results] == [visible.memory_id]


def test_search_limit_is_applied_after_expired_entries_are_filtered(
    service: ScopedMemoryService,
    clock: MutableClock,
) -> None:
    visible = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Persistent needle memory.",
        source_ref="visible-before-expired-batch",
    )
    clock.value += timedelta(minutes=1)
    for index in range(1000):
        service.create(
            content=f"Expired needle memory {index}.",
            scope_kind="session",
            scope_key="session-a",
            source_kind="manual",
            source_ref=f"expired-batch-{index}",
            actor_user_id="owner-a",
            review_status="accepted",
            expires_at=clock.value + timedelta(minutes=1),
        )
    clock.value += timedelta(minutes=2)

    results = service.search(
        "needle",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-a",
        ),
    )

    assert [entry.memory_id for entry in results] == [visible.memory_id]


def test_search_rejects_cross_user_context(service: ScopedMemoryService) -> None:
    _accepted_memory(
        service,
        scope_kind="user",
        scope_key="owner-a",
        content="Owner-only launch plan.",
        source_ref="owner-plan",
    )

    with pytest.raises(PermissionError, match="owner scope"):
        service.search(
            "launch",
            context=MemoryScopeContext(owner_user_id="owner-b"),
        )


def test_expired_and_soft_deleted_entries_are_filtered(
    service: ScopedMemoryService,
    clock: MutableClock,
) -> None:
    expired = service.create(
        content="Expired launch checklist.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="conversation_turn",
        source_ref="run-expired",
        actor_user_id="owner-a",
        review_status="accepted",
        expires_at=clock.value + timedelta(minutes=1),
    )
    deleted = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Deleted launch checklist.",
        source_ref="run-deleted",
    )
    service.delete(
        deleted.memory_id,
        expected_revision=deleted.revision,
        actor_user_id="owner-a",
        reason="obsolete",
    )
    clock.value += timedelta(minutes=2)

    results = service.search(
        "launch",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-a",
        ),
    )

    assert results == []
    assert service.get(expired.memory_id, include_inactive=True).review_status == "expired"


def test_review_requires_matching_revision(service: ScopedMemoryService) -> None:
    entry = service.create(
        content="Pending preference.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="conversation_turn",
        source_ref="run-1",
        actor_user_id="owner-a",
    )

    accepted = service.review(
        entry.memory_id,
        action="accept",
        expected_revision=entry.revision,
        actor_user_id="owner-a",
        reason="verified",
    )

    assert accepted.review_status == "accepted"
    assert accepted.revision == entry.revision + 1
    with pytest.raises(MemoryConflictError, match="revision"):
        service.review(
            entry.memory_id,
            action="reject",
            expected_revision=entry.revision,
            actor_user_id="owner-a",
        )


def test_deleted_memory_still_enforces_optimistic_revision(
    service: ScopedMemoryService,
) -> None:
    entry = service.create(
        content="Delete with revision control.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="delete-revision",
        actor_user_id="owner-a",
    )
    deleted = service.delete(
        entry.memory_id,
        expected_revision=entry.revision,
        actor_user_id="owner-a",
    )

    with pytest.raises(MemoryConflictError, match="revision"):
        service.delete(
            entry.memory_id,
            expected_revision=entry.revision,
            actor_user_id="owner-a",
        )

    repeated = service.delete(
        entry.memory_id,
        expected_revision=deleted.revision,
        actor_user_id="owner-a",
    )
    assert repeated == deleted


def test_provenance_ttl_and_audit_survive_restart(
    tmp_path,
    clock: MutableClock,
) -> None:
    path = tmp_path / "memory" / "catalog.sqlite3"
    first = ScopedMemoryService(path, owner_user_id="owner-a", clock=clock)
    entry = first.create(
        content="The preferred language is Traditional Chinese.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="conversation_turn",
        source_ref="run-42",
        source_session_name="session-a",
        source_character_name="character-a",
        actor_user_id="operator-a",
        expires_at=clock.value + timedelta(days=30),
    )

    second = ScopedMemoryService(path, owner_user_id="owner-a", clock=clock)
    restored = second.get(entry.memory_id)
    audit = second.list_audit(memory_id=entry.memory_id)

    assert restored.source_kind == "conversation_turn"
    assert restored.source_ref == "run-42"
    assert restored.source_session_name == "session-a"
    assert restored.source_character_name == "character-a"
    assert restored.expires_at == clock.value + timedelta(days=30)
    assert audit[0].action == "create"
    assert audit[0].actor_user_id == "operator-a"


def test_session_purge_does_not_remove_user_or_character_memory(
    service: ScopedMemoryService,
) -> None:
    session_entry = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Session-only record.",
        source_ref="session-record",
    )
    character_entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Character record.",
        source_ref="character-record",
    )
    user_entry = _accepted_memory(
        service,
        scope_kind="user",
        scope_key="owner-a",
        content="User record.",
        source_ref="user-record",
    )

    deleted_count = service.delete_session(
        "session-a",
        actor_user_id="owner-a",
        reason="session deleted",
    )

    assert deleted_count == 1
    assert service.get(session_entry.memory_id, include_inactive=True).deleted_at is not None
    assert service.get(character_entry.memory_id).deleted_at is None
    assert service.get(user_entry.memory_id).deleted_at is None


def test_character_delete_soft_deletes_character_memory_and_recreation_is_clean(
    service: ScopedMemoryService,
) -> None:
    old_entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Old character speaking preference.",
        source_ref="character-before-delete",
    )

    deleted_count = service.delete_character(
        "character-a",
        actor_user_id="owner-a",
        reason="character deleted",
    )

    assert deleted_count == 1
    assert service.get(old_entry.memory_id, include_inactive=True).deleted_at is not None

    new_entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="New character speaking preference.",
        source_ref="character-after-recreate",
    )
    results = service.search(
        "character speaking preference",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            character_name="character-a",
        ),
    )

    assert [entry.memory_id for entry in results] == [new_entry.memory_id]


def test_character_delete_receipt_restores_memory_and_audit(
    service: ScopedMemoryService,
) -> None:
    entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Restore this Character memory after a failed deletion.",
        source_ref="character-delete-rollback",
    )

    receipt = service.delete_character_with_receipt(
        "character-a",
        actor_user_id="owner-a",
        reason="character deletion started",
    )
    deleted = service.get(entry.memory_id, include_inactive=True)
    restored_count = service.restore_character_delete(
        receipt,
        actor_user_id="owner-a",
        reason="role deletion failed",
    )
    restored = service.get(entry.memory_id)
    audit_actions = [
        item.action for item in service.list_audit(memory_id=entry.memory_id)
    ]

    assert receipt.count == 1
    assert deleted.deleted_at == receipt.deleted_at
    assert deleted.revision == entry.revision + 1
    assert restored_count == 1
    assert restored.deleted_at is None
    assert restored.review_status == "accepted"
    assert restored.revision == entry.revision + 2
    assert sorted(audit_actions) == [
        "create",
        "delete_character",
        "restore_character_delete",
    ]


def test_character_delete_receipt_count_mismatch_does_not_partially_restore(
    service: ScopedMemoryService,
) -> None:
    entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Keep the scope deleted when its receipt is stale.",
        source_ref="character-delete-stale-receipt",
    )
    receipt = service.delete_character_with_receipt(
        "character-a",
        actor_user_id="owner-a",
    )

    with pytest.raises(MemoryConflictError, match="scope changed"):
        service.restore_character_delete(
            replace(receipt, count=receipt.count + 1),
            actor_user_id="owner-a",
        )

    stored = service.get(entry.memory_id, include_inactive=True)
    assert stored.deleted_at == receipt.deleted_at
    assert stored.revision == entry.revision + 1
    assert sorted(
        item.action for item in service.list_audit(memory_id=entry.memory_id)
    ) == ["create", "delete_character"]


def test_secret_like_content_is_redacted_before_persistence(
    service: ScopedMemoryService,
) -> None:
    entry = service.create(
        content=(
            "Use Authorization: Bearer very-secret-value and token "
            "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi for the test."
        ),
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="secret-redaction-test",
        actor_user_id="owner-a",
    )

    assert "very-secret-value" not in entry.content
    assert "123456789:" not in entry.content
    assert "[REDACTED]" in entry.content


def test_secret_like_source_reference_is_redacted_before_persistence(
    service: ScopedMemoryService,
) -> None:
    entry = service.create(
        content="Safe memory content.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="Authorization: Bearer very-secret-source-value",
        actor_user_id="owner-a",
    )

    assert "very-secret-source-value" not in entry.source_ref
    assert "[REDACTED]" in entry.source_ref


def test_inline_secret_assignments_are_redacted_from_memory(
    service: ScopedMemoryService,
) -> None:
    entry = service.create(
        content=(
            "api_key=memory-api-canary password='memory-password-canary' "
            "https://example.invalid/?token=memory-query-canary&safe=1"
        ),
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="inline-secret-assignment-test",
        actor_user_id="owner-a",
    )

    assert "memory-api-canary" not in entry.content
    assert "memory-password-canary" not in entry.content
    assert "memory-query-canary" not in entry.content
    assert entry.content.count("[REDACTED]") == 3


def test_second_owner_cannot_read_or_mutate_first_owner_memory(
    tmp_path,
    clock: MutableClock,
) -> None:
    path = tmp_path / "memory" / "catalog.sqlite3"
    owner_a = ScopedMemoryService(path, owner_user_id="owner-a", clock=clock)
    entry = owner_a.create(
        content="Owner A private memory.",
        scope_kind="user",
        scope_key="owner-a",
        source_kind="manual",
        source_ref="owner-a-source",
        actor_user_id="owner-a",
    )
    owner_b = ScopedMemoryService(path, owner_user_id="owner-b", clock=clock)

    with pytest.raises(KeyError, match="not found"):
        owner_b.get(entry.memory_id, include_inactive=True)
    assert owner_b.list_entries(include_inactive=True) == []
    assert owner_b.list_audit(memory_id=entry.memory_id) == []


def test_session_rename_preserves_memory_and_provenance(
    service: ScopedMemoryService,
) -> None:
    entry = _accepted_memory(
        service,
        scope_kind="session",
        scope_key="session-a",
        content="Renamed session keeps this fact.",
        source_ref="run-rename",
    )

    count = service.rename_session(
        "session-a",
        "session-renamed",
        actor_user_id="owner-a",
    )
    restored = service.get(entry.memory_id)

    assert count == 1
    assert restored.scope_key == "session-renamed"
    assert restored.source_session_name == "session-renamed"
    assert service.search(
        "keeps this fact",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-a",
            character_name="character-a",
        ),
    ) == []
    assert service.search(
        "keeps this fact",
        context=MemoryScopeContext(
            owner_user_id="owner-a",
            session_name="session-renamed",
            character_name="character-a",
        ),
    )[0].memory_id == entry.memory_id


def test_character_rename_preserves_character_scoped_memory(
    service: ScopedMemoryService,
) -> None:
    entry = _accepted_memory(
        service,
        scope_kind="character",
        scope_key="character-a",
        content="Character-specific speaking preference.",
        source_ref="character-rename",
    )

    count = service.rename_character(
        "character-a",
        "character-renamed",
        actor_user_id="owner-a",
    )
    restored = service.get(entry.memory_id)

    assert count == 1
    assert restored.scope_key == "character-renamed"
    assert restored.source_character_name == "character-renamed"


def test_bulk_scope_mutations_preserve_revision_and_audit_counts(
    service: ScopedMemoryService,
) -> None:
    entries = [
        _accepted_memory(
            service,
            scope_kind="session",
            scope_key="session-a",
            content=f"Bulk lifecycle memory {index}.",
            source_ref=f"bulk-{index}",
        )
        for index in range(3)
    ]

    renamed_count = service.rename_session(
        "session-a",
        "session-b",
        actor_user_id="owner-a",
    )
    deleted_count = service.delete_session(
        "session-b",
        actor_user_id="owner-a",
    )
    audit = service.list_audit(limit=100)

    assert renamed_count == 3
    assert deleted_count == 3
    assert sum(item.action == "rename_session" for item in audit) == 3
    assert sum(item.action == "delete_session" for item in audit) == 3
    for entry in entries:
        stored = service.get(entry.memory_id, include_inactive=True)
        assert stored.scope_key == "session-b"
        assert stored.source_session_name == "session-b"
        assert stored.deleted_at is not None
        assert stored.revision == entry.revision + 2


def test_reopen_purges_only_inactive_memory_audit_and_preserves_active_trail(
    tmp_path,
    clock: MutableClock,
) -> None:
    path = tmp_path / "memory" / "catalog.sqlite3"
    first = ScopedMemoryService(
        path,
        owner_user_id="owner-a",
        clock=clock,
        retention_days=90,
    )
    active = first.create(
        content="Active memory keeps its audit trail beyond retention.",
        scope_kind="session",
        scope_key="session-active",
        source_kind="manual",
        source_ref="retention-active",
        actor_user_id="owner-a",
        expires_at=clock.value + timedelta(days=200),
    )
    active = first.review(
        active.memory_id,
        action="accept",
        expected_revision=active.revision,
        actor_user_id="operator-a",
        reason="approved for long-term use",
    )
    deleted = _accepted_memory(
        first,
        scope_kind="session",
        scope_key="session-a",
        content="Old deleted memory should be physically purged.",
        source_ref="retention-deleted",
    )
    expired = first.create(
        content="Old expired memory should be physically purged.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="retention-expired",
        actor_user_id="owner-a",
        review_status="accepted",
        expires_at=clock.value + timedelta(days=1),
    )
    first.delete(
        deleted.memory_id,
        expected_revision=deleted.revision,
        actor_user_id="owner-a",
    )
    other_owner = ScopedMemoryService(
        path,
        owner_user_id="owner-b",
        clock=clock,
        retention_days=90,
    )
    other_deleted = _accepted_memory(
        other_owner,
        scope_kind="session",
        scope_key="session-b",
        content="Other owner audit must remain isolated.",
        source_ref="retention-other-owner",
    )
    other_owner.delete(
        other_deleted.memory_id,
        expected_revision=other_deleted.revision,
        actor_user_id="owner-b",
    )
    first.close()
    other_owner.close()

    clock.value += timedelta(days=100)
    reopened = ScopedMemoryService(
        path,
        owner_user_id="owner-a",
        clock=clock,
        retention_days=90,
    )
    try:
        assert reopened.get(active.memory_id).content.startswith("Active memory")
        assert sorted(
            item.action for item in reopened.list_audit(memory_id=active.memory_id)
        ) == ["accept", "create"]
        with pytest.raises(KeyError, match="not found"):
            reopened.get(deleted.memory_id, include_inactive=True)
        with pytest.raises(KeyError, match="not found"):
            reopened.get(expired.memory_id, include_inactive=True)
        assert reopened.list_audit(memory_id=deleted.memory_id) == []
        assert reopened.list_audit(memory_id=expired.memory_id) == []
    finally:
        reopened.close()

    other_repository = SQLiteMemoryRepository(path)
    try:
        assert other_repository.get(
            other_deleted.memory_id,
            owner_user_id="owner-b",
        ) is not None
        assert sorted(
            item.action
            for item in other_repository.list_audit(
                owner_user_id="owner-b",
                memory_id=other_deleted.memory_id,
            )
        ) == ["create", "delete"]
    finally:
        other_repository.close()


def test_expired_memory_can_be_extended_and_deleted(
    service: ScopedMemoryService,
    clock: MutableClock,
) -> None:
    extendable = service.create(
        content="Keep this accepted memory after extending it.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="expired-extend",
        actor_user_id="owner-a",
        review_status="accepted",
        expires_at=clock.value + timedelta(minutes=1),
    )
    deletable = service.create(
        content="Delete this expired memory.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="expired-delete",
        actor_user_id="owner-a",
        review_status="accepted",
        expires_at=clock.value + timedelta(minutes=1),
    )
    clock.value += timedelta(minutes=2)

    assert service.get(extendable.memory_id, include_inactive=True).review_status == "expired"
    extended = service.review(
        extendable.memory_id,
        action="set_expiry",
        expected_revision=extendable.revision,
        actor_user_id="owner-a",
        expires_at=clock.value + timedelta(days=1),
    )
    deleted = service.delete(
        deletable.memory_id,
        expected_revision=deletable.revision,
        actor_user_id="owner-a",
    )

    assert extended.review_status == "accepted"
    assert extended.expires_at == clock.value + timedelta(days=1)
    assert deleted.deleted_at == clock.value


def test_sqlite_transaction_releases_lock_when_begin_fails() -> None:
    lock = Lock()

    class BrokenConnection:
        def execute(self, _statement: str):
            raise RuntimeError("begin failed")

    transaction = _SQLiteTransaction(BrokenConnection(), lock)  # type: ignore[arg-type]

    with pytest.raises(RuntimeError, match="begin failed"):
        transaction.__enter__()

    assert lock.acquire(blocking=False)
    lock.release()


def test_sqlite_transaction_rolls_back_after_commit_failure() -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
    connection.execute(
        """
        CREATE TABLE child (
            parent_id INTEGER,
            FOREIGN KEY (parent_id) REFERENCES parent(id)
                DEFERRABLE INITIALLY DEFERRED
        )
        """,
    )
    transaction = _SQLiteTransaction(connection, Lock())

    with pytest.raises(sqlite3.IntegrityError):
        with transaction as active_connection:
            active_connection.execute("INSERT INTO child(parent_id) VALUES (99)")

    assert not connection.in_transaction
    with transaction as active_connection:
        active_connection.execute("INSERT INTO parent(id) VALUES (1)")
    assert connection.execute("SELECT id FROM parent").fetchone() == (1,)
    connection.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission contract")
def test_memory_database_and_sidecars_use_private_permissions(
    tmp_path,
    clock: MutableClock,
) -> None:
    memory_dir = tmp_path / "memory"
    path = memory_dir / "catalog.sqlite3"
    scoped_service = ScopedMemoryService(
        path,
        owner_user_id="owner-a",
        clock=clock,
    )
    scoped_service.create(
        content="Private local memory.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="permission-test",
        actor_user_id="owner-a",
    )

    assert memory_dir.stat().st_mode & 0o777 == 0o700
    for candidate in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
        if candidate.exists():
            assert candidate.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX symlink contract")
def test_memory_database_rejects_symlink_path(tmp_path) -> None:
    target = tmp_path / "outside.sqlite3"
    target.write_bytes(b"")
    memory_dir = tmp_path / "memory"
    memory_dir.mkdir()
    database_link = memory_dir / "catalog.sqlite3"
    database_link.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        ScopedMemoryService(database_link, owner_user_id="owner-a")
