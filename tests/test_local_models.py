"""Use a loopback model server only. Never load or send a real model."""
import asyncio
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Event, Thread
from time import monotonic, sleep

from fastapi.testclient import TestClient
import pytest
from test_session_efficiency import make_app

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.models import LLMMessage
from echobot.providers.openai_compatible import OpenAICompatibleProvider, OpenAICompatibleSettings


URL = "/api/admin/local-models"


@contextmanager
def loopback_models():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            assert self.path == "/v1/models"
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": [
                {"id": "primary", "capabilities": ["tools", "vision", "not-public"],
                 "context_length": 8192, "secret": "not-public"},
                {"id": "spare"}, {"id": "unapproved"}, {"id": "spare"},
            ]}, ensure_ascii=False).encode())

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/show":
                assert payload == {"model": "primary"}
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"model_info":{"demo.context_length":4096},'
                                 b'"capabilities":["completion","tools"],"template":"private"}')
                return
            assert self.path == "/v1/chat/completions"
            requests.append(payload)
            if payload["model"] == "primary":
                self.send_error(503)
                return
            self.send_response(200)
            self.end_headers()
            if payload.get("stream"):
                self.wfile.write(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n')
                if payload["model"] != "partial":
                    self.wfile.write(b"data: [DONE]\n\n")
            else:
                self.wfile.write(b'{"choices":[{"message":{"role":"assistant","content":"OK"}}]}')

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join(2)


def configure(monkeypatch, base):
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_URL", base)
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_ALLOWED", "primary,spare,partial")
    monkeypatch.delenv("ECHOBOT_LOCAL_MODELS_API_KEY", raising=False)
    monkeypatch.delenv("ECHOBOT_LOCAL_MODEL_FALLBACKS", raising=False)


def test_private_only_catalog_fixed_probe_and_access(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "alpha@example.test")
    admin = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
    other = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}
    with TestClient(make_app(tmp_path)) as client, loopback_models() as (base, requests):
        configure(monkeypatch, "")
        assert client.get(URL, headers=other).status_code == 403
        assert client.post(URL + "/probe", headers=other, json={"model": "spare"}).status_code == 403
        assert client.get(URL, headers=admin).json()["state"] == "disabled"
        configure(monkeypatch, "https://8.8.8.8/v1")
        assert client.get(URL, headers=admin).status_code == 503
        configure(monkeypatch, base)
        response = client.get(URL, headers=admin)
        assert response.status_code == 200 and "no-store" in response.headers["Cache-Control"]
        assert "not-public" not in response.text and "api_key" not in response.text
        data = response.json()
        assert data["latency_ms"] >= 0
        assert [row["id"] for row in data["models"]] == ["primary", "spare", "unapproved"]
        assert data["models"][0]["capabilities"] == ["tools", "vision"]
        assert data["models"][0]["context_length"] == 8192
        assert data["models"][1]["capabilities"] is None
        assert not data["models"][2]["allowed"]
        for body in ({"model": "unapproved"}, {"model": "partial"}, {"model": "spare", "prompt": "custom"},
                     {"model": "spare", "base_url": "https://example.com"}):
            assert client.post(URL + "/probe", headers=admin, json=body).status_code in (403, 422)
        assert not requests
        monkeypatch.delenv("ECHOBOT_LOCAL_MODELS_OLLAMA", raising=False)
        details = URL + "/capabilities"
        assert client.post(details, headers=admin, json={"model": "primary"}).status_code == 403
        monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_OLLAMA", "true")
        response = client.post(details, headers=admin, json={"model": "primary"})
        assert response.json() == {"capabilities": ["completion", "tools"], "context_length": 4096}
        assert client.post(details, headers=admin, json={"model": "partial"}).status_code == 403
        assert not requests
        response = client.post(URL + "/probe", headers=admin, json={"model": "spare"})
        assert response.status_code == 200
        metrics = response.json()
        assert metrics["duration_ms"] >= metrics["first_text_ms"] >= 0
        assert metrics["characters"] == 2 and metrics["characters_per_second"] > 0
        assert "Hi" not in response.text and "messages" not in response.text
        assert len(requests) == 1 and len(requests[0]["messages"]) == 1
        assert not requests[0].get("tools") and requests[0]["max_tokens"] <= 32
        assert client.post(URL + "/probe", headers=admin, json={"model": "primary"}).status_code == 502
        assert client.get(URL, headers=admin).json()["queue"]["active"] == 0


def test_stream_and_nonstream_only_fail_over_explicitly_before_output(monkeypatch):
    async def scenario(base, requests):
        def provider(model):
            return OpenAICompatibleProvider(OpenAICompatibleSettings("", model, base))

        messages = [LLMMessage(role="user", content="synthetic")]
        with pytest.raises(RuntimeError):
            await provider("primary").generate(messages)
        assert [item["model"] for item in requests] == ["primary"]
        monkeypatch.setenv("ECHOBOT_LOCAL_MODEL_FALLBACKS", '{"primary":"unapproved"}')
        with pytest.raises(RuntimeError):
            await provider("primary").generate(messages)
        assert len(requests) == 2
        monkeypatch.setenv("ECHOBOT_LOCAL_MODEL_FALLBACKS", '{"primary":"spare","partial":"spare"}')
        assert (await provider("primary").generate(messages)).message.content == "OK"
        assert [x async for x in provider("primary").stream_generate(messages)] == ["Hi"]
        assert [item["model"] for item in requests[2:]] == ["primary", "spare"] * 2
        partial = []
        with pytest.raises(RuntimeError):
            async for chunk in provider("partial").stream_generate(messages):
                partial.append(chunk)
        assert partial == ["Hi"] and requests[-1]["model"] == "partial"

    with loopback_models() as (base, requests):
        configure(monkeypatch, base)
        asyncio.run(scenario(base, requests))


def test_bounded_fifo_queue_cancellation_and_release():
    from echobot.providers.local_models import InferenceQueue, QueueBusy

    gate = InferenceQueue(capacity=1, waiting_limit=2, timeout=2)
    started = []
    cancelled = Event()

    def worker(index, stop=None):
        with gate.slot(stop) as ready:
            if ready:
                started.append(index)

    def wait_for(count):
        deadline = monotonic() + 2
        while gate.snapshot()["waiting"] != count and monotonic() < deadline:
            sleep(0.005)
        assert gate.snapshot()["waiting"] == count

    with gate.slot():
        first = Thread(target=worker, args=(1, cancelled))
        first.start()
        wait_for(1)
        second = Thread(target=worker, args=(2,))
        second.start()
        wait_for(2)
        with pytest.raises(QueueBusy):
            with gate.slot():
                pass
        cancelled.set()
        wait_for(1)
        third = Thread(target=worker, args=(3,))
        third.start()
        wait_for(2)
    for thread in [first, second, third]:
        thread.join(3)
        assert not thread.is_alive()
    assert started == [2, 3]
    assert gate.snapshot()["active"] == gate.snapshot()["waiting"] == 0


def test_local_inference_never_replays_partial_response_tools_or_auth_failures(monkeypatch):
    from urllib.error import HTTPError
    from echobot.providers.local_models import local_inference
    configure(monkeypatch, "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("ECHOBOT_LOCAL_MODEL_FALLBACKS", '{"primary":"spare"}')
    for code, partial, tools in [(503, True, []), (503, False, [{"type": "function"}]), (401, False, [])]:
        calls = []

        def send(body):
            calls.append(body["model"])
            if partial:
                yield "first"
            raise RuntimeError("rejected") from HTTPError("", code, "", {}, None)

        with pytest.raises(RuntimeError):
            list(local_inference({"model": "primary", "tools": tools}, send))
        assert calls == ["primary"]
