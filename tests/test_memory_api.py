from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from echobot.app.auth import AccessRole
from echobot.app.routers import memory_entries
from echobot.app.state import (
    get_app_runtime,
    get_request_access_role,
    require_admin_user,
    require_operator_user,
)
from echobot.memory import ScopedMemoryService


class FakeSessionService:
    def __init__(self, names: set[str]) -> None:
        self.names = names

    async def load_session(self, name: str):
        if name not in self.names:
            raise FileNotFoundError(name)
        return SimpleNamespace(name=name)


class FakeRoleService:
    def __init__(self, names: set[str]) -> None:
        self.names = names

    async def get_role(self, name: str):
        if name not in self.names:
            raise ValueError(name)
        return SimpleNamespace(name=name)


def _client(tmp_path, *, role: AccessRole) -> tuple[TestClient, ScopedMemoryService]:
    service = ScopedMemoryService(
        tmp_path / role.value / "memory" / "catalog.sqlite3",
        owner_user_id="owner-a",
        clock=lambda: datetime(2026, 8, 3, 8, 0, tzinfo=UTC),
    )
    runtime = SimpleNamespace(
        context=SimpleNamespace(
            owner_user_id="owner-a",
            memory_support=SimpleNamespace(service=service),
        ),
        session_service=FakeSessionService({"session-a", "session-b"}),
        role_service=FakeRoleService({"character-a", "character-b"}),
    )
    app = FastAPI()
    app.include_router(memory_entries.router, prefix="/api")
    app.dependency_overrides[get_app_runtime] = lambda: runtime
    app.dependency_overrides[get_request_access_role] = lambda: role
    app.dependency_overrides[require_operator_user] = lambda: "actor@example.com"
    if role is AccessRole.ADMIN:
        app.dependency_overrides[require_admin_user] = lambda: "actor@example.com"
    return TestClient(app), service


def test_admin_can_create_review_list_and_delete_memory(tmp_path) -> None:
    client, _service = _client(tmp_path, role=AccessRole.ADMIN)

    created = client.post(
        "/api/memory/entries",
        json={
            "content": "Preferred response language is Traditional Chinese.",
            "scope_kind": "session",
            "scope_key": "session-a",
            "expires_at": "2026-09-03T08:00:00Z",
        },
    )
    assert created.status_code == 201
    entry = created.json()
    assert entry["review_status"] == "pending"
    assert entry["source_kind"] == "manual_api"

    reviewed = client.patch(
        f"/api/memory/entries/{entry['memory_id']}",
        json={
            "action": "accept",
            "expected_revision": entry["revision"],
            "reason": "operator verified",
        },
    )
    assert reviewed.status_code == 200
    reviewed_entry = reviewed.json()
    assert reviewed_entry["review_status"] == "accepted"

    listed = client.get(
        "/api/memory/entries",
        params={"scope_kind": "session", "scope_key": "session-a"},
    )
    assert listed.status_code == 200
    assert [item["memory_id"] for item in listed.json()["entries"]] == [
        entry["memory_id"]
    ]

    deleted = client.request(
        "DELETE",
        f"/api/memory/entries/{entry['memory_id']}",
        params={"session_name": "session-a"},
        json={"expected_revision": reviewed_entry["revision"]},
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted_at"] is not None


def test_memory_insights_respect_operator_session_boundary_and_budget(tmp_path) -> None:
    admin, service = _client(tmp_path, role=AccessRole.ADMIN)
    first = service.create(
        content="Preferred response language is Traditional Chinese.",
        scope_kind="session", scope_key="session-a", source_kind="manual",
        source_ref="first", actor_user_id="owner-a", review_status="accepted",
    )
    duplicate = service.create(
        content="Preferred response language is Traditional Chinese.",
        scope_kind="session", scope_key="session-a", source_kind="manual",
        source_ref="duplicate", actor_user_id="owner-a", review_status="accepted",
    )
    conflict = service.create(
        content="我不喜歡喝咖啡",
        scope_kind="session", scope_key="session-a", source_kind="manual",
        source_ref="conflict", actor_user_id="owner-a", review_status="accepted",
    )
    preference = service.create(
        content="我喜歡喝咖啡",
        scope_kind="session", scope_key="session-a", source_kind="manual",
        source_ref="preference", actor_user_id="owner-a", review_status="accepted",
    )
    other = service.create(
        content="secret from another session", scope_kind="session", scope_key="session-b",
        source_kind="manual", source_ref="other", actor_user_id="owner-a", review_status="accepted",
    )
    user_scope = service.create(
        content="private user scope preference", scope_kind="user", scope_key="owner-a",
        source_kind="manual", source_ref="user", actor_user_id="owner-a", review_status="accepted",
    )
    insight = admin.post("/api/memory/entries/insights", json={
        "session_name": "session-a", "query": "", "max_context_chars": 20,
    })
    assert insight.status_code == 200
    assert insight.headers["cache-control"] == "no-store"
    body = insight.json()
    assert body["context_characters"] <= 20
    assert {first.memory_id, duplicate.memory_id} <= set(body["duplicate_groups"][0])
    assert all(other.memory_id not in group for group in body["duplicate_groups"])
    assert all(other.memory_id not in item["entry_ids"] for item in body["possible_conflicts"])
    assert user_scope.memory_id not in {entry["memory_id"] for entry in body["entries"]}
    assert frozenset({conflict.memory_id, preference.memory_id}) in {
        frozenset(item["entry_ids"]) for item in body["possible_conflicts"]
    }

    operator, operator_service = _client(tmp_path, role=AccessRole.OPERATOR)
    for scope, key in [("session", "session-a"), ("session", "session-b"), ("user", "owner-a")]:
        operator_service.create(
            content="search " + key, scope_kind=scope, scope_key=key, source_kind="manual",
            source_ref=key, actor_user_id="owner-a", review_status="accepted",
        )
    visible = operator.post("/api/memory/entries/insights", json={"session_name": "session-a"})
    assert [item["content"] for item in visible.json()["entries"]] == ["search session-a"]
    assert "session-b" not in visible.text and "search owner-a" not in visible.text
    assert operator.post("/api/memory/entries/insights", json={}).status_code == 422


def test_memory_delete_requires_json_body_and_does_not_accept_query_reason(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.ADMIN)
    entry = service.create(
        content="Delete body contract.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="delete-body",
        actor_user_id="owner-a",
    )

    query_only = client.delete(
        f"/api/memory/entries/{entry.memory_id}",
        params={"expected_revision": entry.revision, "reason": "must-not-be-query"},
    )
    assert query_only.status_code == 415

    wrong_content_type = client.request(
        "DELETE",
        f"/api/memory/entries/{entry.memory_id}",
        content='{"expected_revision": 1}',
        headers={"content-type": "text/plain"},
    )
    assert wrong_content_type.status_code == 415

    deleted = client.request(
        "DELETE",
        f"/api/memory/entries/{entry.memory_id}",
        json={"expected_revision": entry.revision, "reason": "operator cleanup"},
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted_at"] is not None


def test_operator_must_select_session_and_cannot_access_character_memory(
    tmp_path,
) -> None:
    client, service = _client(tmp_path, role=AccessRole.OPERATOR)
    character_entry = service.create(
        content="Character-only memory.",
        scope_kind="character",
        scope_key="character-a",
        source_kind="manual",
        source_ref="character-source",
        actor_user_id="owner-a",
    )

    missing_session = client.get("/api/memory/entries")
    assert missing_session.status_code == 400

    hidden = client.get(
        f"/api/memory/entries/{character_entry.memory_id}",
        params={"session_name": "session-a"},
    )
    assert hidden.status_code == 403

    create_character = client.post(
        "/api/memory/entries",
        json={
            "content": "Operator cannot create character memory.",
            "scope_kind": "character",
            "scope_key": "character-a",
            "session_name": "session-a",
        },
    )
    assert create_character.status_code == 403


def test_operator_can_review_only_selected_session_memory(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.OPERATOR)
    session_a = service.create(
        content="Session A candidate.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="conversation_turn",
        source_ref="run-a",
        actor_user_id="owner-a",
    )
    session_b = service.create(
        content="Session B candidate.",
        scope_kind="session",
        scope_key="session-b",
        source_kind="conversation_turn",
        source_ref="run-b",
        actor_user_id="owner-a",
    )

    allowed = client.patch(
        f"/api/memory/entries/{session_a.memory_id}",
        params={"session_name": "session-a"},
        json={"action": "accept", "expected_revision": session_a.revision},
    )
    assert allowed.status_code == 200

    blocked = client.patch(
        f"/api/memory/entries/{session_b.memory_id}",
        params={"session_name": "session-a"},
        json={"action": "accept", "expected_revision": session_b.revision},
    )
    assert blocked.status_code == 403


def test_operator_review_rejects_scope_change_after_authorization(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.OPERATOR)
    entry = service.create(
        content="Authorized only for Session A.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="review-scope-race",
        actor_user_id="owner-a",
    )
    original_review = service.review
    moved = False

    def move_before_operator_review(memory_id: str, **kwargs):
        nonlocal moved
        if not moved:
            moved = True
            current = service.get(memory_id, include_inactive=True)
            original_review(
                memory_id,
                action="snooze",
                expected_revision=current.revision,
                actor_user_id="owner-a",
                target_scope_kind="session",
                target_scope_key="session-b",
            )
        return original_review(memory_id, **kwargs)

    service.review = move_before_operator_review  # type: ignore[method-assign]
    response = client.patch(
        f"/api/memory/entries/{entry.memory_id}",
        params={"session_name": "session-a"},
        json={
            "action": "accept",
            "expected_revision": entry.revision + 1,
        },
    )

    assert response.status_code == 403
    stored = service.get(entry.memory_id, include_inactive=True)
    assert stored.scope_key == "session-b"
    assert stored.review_status == "pending"


def test_operator_delete_rejects_scope_change_after_authorization(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.OPERATOR)
    entry = service.create(
        content="Delete authorization belongs to Session A.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="delete-scope-race",
        actor_user_id="owner-a",
    )
    original_delete = service.delete
    original_review = service.review
    moved = False

    def move_before_operator_delete(memory_id: str, **kwargs):
        nonlocal moved
        if not moved:
            moved = True
            current = service.get(memory_id, include_inactive=True)
            original_review(
                memory_id,
                action="snooze",
                expected_revision=current.revision,
                actor_user_id="owner-a",
                target_scope_kind="session",
                target_scope_key="session-b",
            )
        return original_delete(memory_id, **kwargs)

    service.delete = move_before_operator_delete  # type: ignore[method-assign]
    response = client.request(
        "DELETE",
        f"/api/memory/entries/{entry.memory_id}",
        params={"session_name": "session-a"},
        json={"expected_revision": entry.revision + 1},
    )

    assert response.status_code == 403
    stored = service.get(entry.memory_id, include_inactive=True)
    assert stored.scope_key == "session-b"
    assert stored.deleted_at is None


def test_memory_mutations_require_json_content_type(tmp_path) -> None:
    client, _service = _client(tmp_path, role=AccessRole.ADMIN)

    response = client.post(
        "/api/memory/entries",
        content="not-json",
        headers={"content-type": "text/plain"},
    )

    assert response.status_code == 415


def test_admin_scope_reassignment_requires_existing_target(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.ADMIN)
    entry = service.create(
        content="Candidate for reassignment.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="reassign-target",
        actor_user_id="owner-a",
    )

    missing_session = client.patch(
        f"/api/memory/entries/{entry.memory_id}",
        json={
            "action": "accept",
            "expected_revision": entry.revision,
            "target_scope_kind": "session",
            "target_scope_key": "missing-session",
        },
    )
    missing_character = client.patch(
        f"/api/memory/entries/{entry.memory_id}",
        json={
            "action": "accept",
            "expected_revision": entry.revision,
            "target_scope_kind": "character",
            "target_scope_key": "missing-character",
        },
    )

    assert missing_session.status_code == 404
    assert missing_character.status_code == 404


def test_admin_cannot_create_memory_for_missing_character(tmp_path) -> None:
    client, _service = _client(tmp_path, role=AccessRole.ADMIN)

    response = client.post(
        "/api/memory/entries",
        json={
            "content": "This target does not exist.",
            "scope_kind": "character",
            "scope_key": "missing-character",
        },
    )

    assert response.status_code == 404


def test_admin_scope_reassignment_collision_returns_conflict(tmp_path) -> None:
    client, service = _client(tmp_path, role=AccessRole.ADMIN)
    first = service.create(
        content="Same provenance and content.",
        scope_kind="session",
        scope_key="session-a",
        source_kind="manual",
        source_ref="same-source",
        actor_user_id="owner-a",
    )
    second = service.create(
        content="Same provenance and content.",
        scope_kind="session",
        scope_key="session-b",
        source_kind="manual",
        source_ref="same-source",
        actor_user_id="owner-a",
    )

    collision = client.patch(
        f"/api/memory/entries/{second.memory_id}",
        json={
            "action": "accept",
            "expected_revision": second.revision,
            "target_scope_kind": "session",
            "target_scope_key": "session-a",
        },
    )

    assert first.memory_id != second.memory_id
    assert collision.status_code == 409


def test_memory_preview_normalizes_text_without_rewriting_and_flags_negation(tmp_path):
    client, service = _client(tmp_path, role=AccessRole.OPERATOR)
    rows = [
        service.create(
            content=text, scope_kind="session", scope_key="session-a",
            source_kind="manual", source_ref=str(i), actor_user_id="owner-a",
            review_status="accepted",
        )
        for i, text in enumerate(["Ｆｏｏ  BAR", "foo bar", "我需要提醒", "我不需要提醒", "预订座位", "不预订座位"])
    ]
    def inspect(query):
        return client.post("/api/memory/entries/insights", json={
            "session_name": "session-a", "query": query,
        }).json()
    result = inspect("Foo bar")
    assert {item["content"] for item in result["entries"]} == {"Ｆｏｏ  BAR", "foo bar"}
    assert set(result["duplicate_groups"][0]) == {rows[0].memory_id, rows[1].memory_id}
    assert not result["possible_conflicts"]
    pairs = {frozenset(item["entry_ids"]) for item in inspect("")["possible_conflicts"]}
    for i in (2, 4):
        assert frozenset({rows[i].memory_id, rows[i + 1].memory_id}) in pairs
