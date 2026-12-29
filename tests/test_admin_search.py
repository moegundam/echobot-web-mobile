from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from echobot.app.routers.health import router
from echobot.app.services import admin_search
from echobot.app.state import get_admin_runtime


class _Sessions:
    async def list_sessions(self):
        return [
            SimpleNamespace(
                name="Private Planning",
                role_name="operator",
                compressed_summary="never expose this prompt-like summary",
            ),
            SimpleNamespace(name="Release Notes", role_name="default"),
        ]


class _Registry:
    def cards(self):
        return [SimpleNamespace(name="Mika"), SimpleNamespace(name="Operator")]


def _runtime():
    return SimpleNamespace(
        session_service=_Sessions(),
        context=SimpleNamespace(role_registry=_Registry()),
    )


def test_admin_search_is_case_insensitive_and_never_returns_session_content(monkeypatch) -> None:
    async def profiles(_runtime):
        return {
            "profiles": [
                {
                    "profile_id": "local-fast",
                    "label": "Fast local",
                    "chat": {"model": "qwen-32b", "api_key": "never-return"},
                }
            ]
        }

    monkeypatch.setattr(admin_search, "model_profiles_payload", profiles)

    result = asyncio.run(admin_search.admin_search(_runtime(), "LOCAL"))

    assert result == {
        "items": [{"type": "model", "id": "local-fast", "name": "Fast local"}],
        "partial": False,
    }
    assert "never-return" not in str(result)
    assert "never expose" not in str(result)


def test_admin_search_returns_empty_result_for_blank_query(monkeypatch) -> None:
    async def unexpected_profiles(_runtime):
        raise AssertionError("blank searches must not inspect profiles")

    monkeypatch.setattr(admin_search, "model_profiles_payload", unexpected_profiles)

    assert asyncio.run(admin_search.admin_search(_runtime(), "   ")) == {
        "items": [],
        "partial": False,
    }


def test_admin_search_marks_per_type_limit_as_partial(monkeypatch) -> None:
    runtime = _runtime()
    runtime.session_service = type(
        "Sessions",
        (),
        {"list_sessions": lambda self: _sessions_with_many_matches()},
    )()

    async def profiles(_runtime):
        return {"profiles": []}

    monkeypatch.setattr(admin_search, "model_profiles_payload", profiles)
    result = asyncio.run(admin_search.admin_search(runtime, "session"))

    assert len([item for item in result["items"] if item["type"] == "session"]) == 8
    assert result["partial"] is True


async def _sessions_with_many_matches():
    return [SimpleNamespace(name=f"Session {index}", role_name="default") for index in range(10)]


def test_admin_search_endpoint_is_private_no_store_and_admin_runtime_scoped(monkeypatch) -> None:
    async def profiles(_runtime):
        return {"profiles": []}

    monkeypatch.setattr(admin_search, "model_profiles_payload", profiles)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_admin_runtime] = _runtime

    response = TestClient(app).get("/api/admin/search", params={"q": "planning"})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {
        "items": [{"type": "session", "id": "Private Planning", "name": "Private Planning"}],
        "partial": False,
    }


def test_admin_search_endpoint_rejects_queries_longer_than_100_characters() -> None:
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_admin_runtime] = _runtime

    response = TestClient(app).get("/api/admin/search", params={"q": "x" * 101})

    assert response.status_code == 422
