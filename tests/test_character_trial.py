from __future__ import annotations

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from echobot.app.routers import character_trial
from echobot.app.state import require_admin_user
from echobot.models import LLMMessage, LLMResponse


class FakeProvider:
    def __init__(self, model: str) -> None:
        self.model = model
        self.calls = []

    async def generate(self, messages, *, tools=None, tool_choice=None, temperature=None, max_tokens=None):
        self.calls.append((messages, tools, tool_choice, temperature, max_tokens))
        return LLMResponse(message=LLMMessage(role="assistant", content="trial reply"), model=self.model)


def _client(monkeypatch, *, endpoint: str = "http://192.168.1.7/v1", allowed: str = "local-a"):
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_URL", endpoint)
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_ALLOWED", allowed)
    created = []

    def factory(settings):
        provider = FakeProvider(settings.model)
        created.append(provider)
        return provider

    monkeypatch.setattr(character_trial.CharacterTrialService, "provider_factory", staticmethod(factory))
    app = FastAPI()
    app.include_router(character_trial.router, prefix="/api")
    app.dependency_overrides[require_admin_user] = lambda: "admin@example.test"
    return TestClient(app), created


def test_trial_uses_only_explicit_allowed_model_and_bounded_stateless_messages(monkeypatch) -> None:
    client, created = _client(monkeypatch)
    response = client.post("/api/admin/character-trial", json={
        "prompt": "You are concise.", "message": "Hello", "model": "local-a",
    })

    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json() == {"reply": "trial reply", "model": "local-a"}
    messages, tools, tool_choice, temperature, max_tokens = created[0].calls[0]
    assert [(item.role, item.content) for item in messages] == [("system", "You are concise."), ("user", "Hello")]
    assert tools is None and tool_choice is None
    assert temperature == 0 and max_tokens <= 128


@pytest.mark.parametrize("endpoint,model,status", [
    ("", "local-a", 403),
    ("https://8.8.8.8/v1", "local-a", 403),
    ("http://192.168.1.7/v1", "other", 403),
    ("http://192.168.1.7/v1", " local-a", 403),
])
def test_trial_fails_closed_without_private_endpoint_or_exact_allowlist(monkeypatch, endpoint, model, status) -> None:
    client, created = _client(monkeypatch, endpoint=endpoint, allowed="local-a")
    response = client.post("/api/admin/character-trial", json={"prompt": "p", "message": "m", "model": model})
    assert response.status_code == status
    assert created == []


def test_trial_requires_admin_and_redacts_provider_failure(monkeypatch) -> None:
    client, _ = _client(monkeypatch)
    def deny_admin():
        raise HTTPException(status_code=403, detail="Admin access is required")

    client.app.dependency_overrides[require_admin_user] = deny_admin
    assert client.post("/api/admin/character-trial", json={"prompt": "p", "message": "m", "model": "local-a"}).status_code == 403

    class FailingProvider:
        async def generate(self, *_args, **_kwargs):
            raise RuntimeError("Bearer secret must not escape")

    monkeypatch.setattr(character_trial.CharacterTrialService, "provider_factory", staticmethod(lambda _settings: FailingProvider()))
    client.app.dependency_overrides[require_admin_user] = lambda: "admin@example.test"
    response = client.post("/api/admin/character-trial", json={"prompt": "p", "message": "m", "model": "local-a"})
    assert response.status_code == 502
    assert "secret" not in response.text.lower()
