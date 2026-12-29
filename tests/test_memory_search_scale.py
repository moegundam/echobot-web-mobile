from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from echobot.memory import MemoryScopeContext, ScopedMemoryService


def _seed_newer_entries(service: ScopedMemoryService, prefix: str) -> None:
    # Keep real creation, validation, SQLite writes and audits. Only group commits.
    repo = service.repository
    with (
        repo._transaction() as connection,
        patch.object(repo, "_transaction", lambda: nullcontext(connection)),
    ):
        for index in range(10_000):
            service.create(
                content=f"{prefix} {index}", scope_kind="session", scope_key="scale-session",
                source_kind="test", source_ref=f"newer-{index}", actor_user_id="owner-a",
                review_status="accepted",
            )


def test_search_and_inspect_find_oldest_chinese_exact_hit_beyond_newest_thousand(tmp_path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    service = ScopedMemoryService(
        tmp_path / "memory.sqlite3",
        owner_user_id="owner-a",
        clock=lambda: now,
    )
    target = service.create(
        content="最早的繁中精確命中",
        scope_kind="session",
        scope_key="scale-session",
        source_kind="test",
        source_ref="oldest-target",
        actor_user_id="owner-a",
        review_status="accepted",
    )
    target_id = target.memory_id
    # Force the target beyond every newer batch, regardless of random ID ordering.
    now += timedelta(seconds=1)
    _seed_newer_entries(service, "後續記憶")
    context = MemoryScopeContext(owner_user_id="owner-a", session_name="scale-session")

    results = service.search("最早的繁中精確命中", context=context)
    facts = service.inspect_context(context=context, query="最早的繁中精確命中")

    assert [entry.memory_id for entry in results] == [target_id]
    assert [entry.memory_id for entry in facts["entries"]] == [target_id]


def test_scaled_search_excludes_expired_and_other_scope_entries(tmp_path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    service = ScopedMemoryService(
        tmp_path / "memory.sqlite3", owner_user_id="owner-a", clock=lambda: now
    )
    visible = service.create(
        content="可見繁中資料", scope_kind="session", scope_key="session-a",
        source_kind="test", source_ref="visible", actor_user_id="owner-a", review_status="accepted",
    )
    service.create(
        content="可見繁中資料", scope_kind="session", scope_key="session-b",
        source_kind="test", source_ref="other", actor_user_id="owner-a", review_status="accepted",
    )
    service.create(
        content="可見繁中資料", scope_kind="session", scope_key="session-a",
        source_kind="test", source_ref="expired", actor_user_id="owner-a", review_status="accepted",
        expires_at=now - timedelta(seconds=1),
    )

    context = MemoryScopeContext(owner_user_id="owner-a", session_name="session-a")
    assert [entry.memory_id for entry in service.search("可見繁中資料", context=context)] == [visible.memory_id]


def test_complete_batched_search_preserves_casefold_substring_and_cjk_partial_matches(tmp_path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    service = ScopedMemoryService(
        tmp_path / "memory.sqlite3", owner_user_id="owner-a", clock=lambda: now
    )
    expected = {}
    for label, content in {
        "casefold": "abc profile",
        "substring": "project planning",
        "cjk": "繁體的中文偏好",
    }.items():
        expected[label] = service.create(
            content=content, scope_kind="session", scope_key="scale-session",
            source_kind="test", source_ref=label, actor_user_id="owner-a",
            review_status="accepted",
        ).memory_id
    now += timedelta(seconds=1)
    _seed_newer_entries(service, "newer scale record")
    context = MemoryScopeContext(owner_user_id="owner-a", session_name="scale-session")

    assert expected["casefold"] in {entry.memory_id for entry in service.search("ABC", context=context)}
    assert expected["substring"] in {entry.memory_id for entry in service.search("pro", context=context)}
    facts = service.inspect_context(context=context, query="繁體中文")
    assert expected["cjk"] in {entry.memory_id for entry in facts["entries"]}
