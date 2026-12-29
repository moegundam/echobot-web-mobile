"""Bounded admin diagnostics. No history, role prompt or client-provided URL."""
from __future__ import annotations

import asyncio
import json
import os
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request

from ...models import LLMMessage
from ...network.http import open_http_url
from ...providers.local_models import (
    allowed_models, check_endpoint, fallback_for, local_endpoint, local_queue,
)
from ...providers.openai_compatible import OpenAICompatibleProvider, OpenAICompatibleSettings

_CAPABILITIES = {"chat", "completion", "tools", "vision", "audio", "thinking", "embedding", "insert"}
_MAX_BYTES = 512 * 1024


class ProbeDenied(ValueError):
    pass


def _key() -> str:
    return os.environ.get("ECHOBOT_LOCAL_MODELS_API_KEY", "").strip()


def _project_models(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise ValueError("Invalid catalog")
    models = {}
    allowed = allowed_models()
    for item in data["data"]:
        if not isinstance(item, dict):
            continue
        name = item.get("id")
        if (not isinstance(name, str) or not 0 < len(name) <= 200 or not name.isprintable()
                or name.strip() != name or name in models):
            continue
        features = item.get("capabilities")
        if isinstance(features, dict):
            features = [key for key, flag in features.items() if flag is True]
        capabilities = sorted(key for key in _CAPABILITIES if isinstance(features, list) and key in features)
        length = item.get("context_length", item.get("max_model_len"))
        models[name] = {
            "id": name, "allowed": name in allowed,
            "capabilities": capabilities or None,
            "context_length": length if type(length) is int and 0 < length <= 1_000_000_000 else None,
            "fallback": fallback_for(name),
        }
        if len(models) == 256:
            break
    return list(models.values())


def _request_json(url: str, body: bytes | None = None) -> Any:
    headers = {"Accept": "application/json"}
    key = _key()
    if key and key != "EMPTY":
        headers["Authorization"] = "Bearer " + key
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, headers=headers, data=body)
    with open_http_url(req, timeout_seconds=5, allow_private=True, require_private=True) as response:
        raw = response.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise ValueError("Catalog too large")
    return json.loads(raw)


def _ollama_enabled(base: str) -> bool:
    return (os.environ.get("ECHOBOT_LOCAL_MODELS_OLLAMA", "").lower() == "true"
            and urlsplit(base).path == "/v1")


def ollama_capabilities(model: str) -> dict[str, Any]:
    base = local_endpoint()
    if not _ollama_enabled(base) or not any(row["id"] == model for row in local_catalog()["models"]):
        raise ProbeDenied()
    data = _request_json(base[:-3] + "/api/show", json.dumps({"model": model}, ensure_ascii=False).encode())
    if not isinstance(data, dict):
        raise ValueError("Invalid metadata")
    info = data.get("model_info")
    length = next((value for key, value in info.items() if key.endswith(".context_length")), None) if isinstance(info, dict) else None
    row = _project_models({"data": [{"id": model, "capabilities": data.get("capabilities"),
                                     "context_length": length}]})[0]
    return {"capabilities": row["capabilities"], "context_length": row["context_length"]}


def local_catalog() -> dict[str, Any]:
    base = local_endpoint()
    if not base:
        return {"state": "disabled", "models": [], "queue": local_queue.snapshot()}
    check_endpoint(base)
    started = perf_counter()
    data = _request_json(base + "/models")
    return {
        "state": "connected", "latency_ms": round((perf_counter() - started) * 1000, 2),
        "models": _project_models(data), "ollama": _ollama_enabled(base), "queue": local_queue.snapshot(),
    }


async def measure_local_model(model: str) -> dict[str, Any]:
    if not local_endpoint() or model not in allowed_models():
        raise ProbeDenied()
    catalog = await asyncio.to_thread(local_catalog)
    if not any(row["id"] == model and row["allowed"] for row in catalog["models"]):
        raise ProbeDenied()
    provider = OpenAICompatibleProvider(OpenAICompatibleSettings(
        api_key=_key(), model=model, base_url=local_endpoint(), timeout=20,
        require_private_network=True, allow_local_fallback=False,
    ))
    start = perf_counter()
    first = None
    count = 0
    async with asyncio.timeout(40):
        async for text in provider.stream_generate(
            [LLMMessage(role="user", content="Reply with just the word Hello.")],
            temperature=0, max_tokens=24,
        ):
            if first is None:
                first = perf_counter()
            count += len(text)
            if count > 4096:
                raise ValueError("Probe was not bounded")
    if first is None or not count:
        raise ValueError("No visible text")
    elapsed = perf_counter() - start
    return {
        "model": model, "first_text_ms": round(1000 * (first - start), 2),
        "duration_ms": round(elapsed * 1000, 2), "characters": count,
        "characters_per_second": round(count / max(elapsed, 0.000001), 2),
    }
