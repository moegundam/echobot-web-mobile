from __future__ import annotations
import asyncio
from types import SimpleNamespace
from echobot.app.services.context_budget import context_budget

def test_context_budget_projects_numbers_not_private_content():
    session = SimpleNamespace(history=[SimpleNamespace(content_text="hello world")], compressed_summary="short summary", metadata={"role_name":"mika"})
    class Sessions:
        async def load_session(self, _): return session
    class Roles:
        async def get_role(self, _): return SimpleNamespace(prompt="character instructions")
    runtime = SimpleNamespace(session_service=Sessions(), role_service=Roles(), context=SimpleNamespace(memory_support=None))
    result = asyncio.run(context_budget(runtime, "demo", context_window=256, reserve=20))
    assert result["unit"] == "approximate_tokens"
    assert result["context_window"] == 256 and result["reserve"] == 20
    assert result["history"] == 3 and result["compressed_summary"] == 4 and result["character_prompt"] == 6
    assert result["memory"] is None
    assert "hello" not in str(result) and "instructions" not in str(result)

def test_context_budget_rejects_impossible_limits():
    try: asyncio.run(context_budget(SimpleNamespace(), "x", context_window=10, reserve=10))
    except ValueError: pass
    else: raise AssertionError("impossible limit accepted")


def test_budget_and_metrics_routes_are_private_read_only(tmp_path):
    from fastapi.testclient import TestClient
    from test_session_efficiency import make_app

    app = make_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.runtime.context.session_store
        store.create_session("estimate")
        api = "/api/admin/context-budget"
        response = client.get(api, params={"session_name": "estimate"})
        assert response.status_code == 200
        assert "no-store" in response.headers["Cache-Control"]
        assert client.get(api, params={"session_name": "missing"}).status_code == 404
        assert client.get(api, params={"session_name": "estimate", "context_window": 900}).status_code == 422
        assert "missing" not in {item.name for item in store.list_sessions()}
        metrics = client.get("/api/admin/local-models/metrics")
        assert metrics.is_success
        assert "no-store" in metrics.headers["Cache-Control"]
        assert "request_total" in metrics.json()
        assert "ttft_ms_p95" in metrics.json()
        assert "queue" in metrics.json()


def test_context_projection_uses_only_accepted_session_budget_non_private():
    from unittest.mock import Mock
    from echobot.session_policy import SessionExecutionPolicy

    session = SimpleNamespace(name="one", history=[SimpleNamespace(content_text="繁體中文")],
                              compressed_summary="", metadata={})

    class Sessions:
        async def load_session(self, name):
            return session

    class Roles:
        async def get_role(self, name):
            return SimpleNamespace(prompt="")

    inspect = Mock(return_value={"context_characters": 13, "entries": ["never emit"]})
    service = SimpleNamespace(inspect_context=inspect)
    runtime = SimpleNamespace(
        context=SimpleNamespace(memory_support=SimpleNamespace(service=service), owner_user_id="owner"),
        session_runtime_override_service=Mock(), session_service=Sessions(), role_service=Roles(),
    )
    runtime.session_runtime_override_service.get_policy.return_value = SessionExecutionPolicy(privacy_mode=True)
    assert asyncio.run(context_budget(runtime, "one"))["memory"] is None
    inspect.assert_not_called()
    runtime.session_runtime_override_service.get_policy.return_value = SessionExecutionPolicy()
    result = asyncio.run(context_budget(runtime, "one"))
    assert result["memory"] > 0
    assert result["history"] >= 3
    assert "never emit" not in str(result)
    assert inspect.call_args.kwargs["context"].session_name == "one"
