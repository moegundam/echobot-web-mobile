from __future__ import annotations

from threading import Event

import pytest

from echobot.providers import local_models


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _enable(monkeypatch):
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_URL", "http://192.168.1.10/v1")
    monkeypatch.setenv("ECHOBOT_LOCAL_MODELS_ALLOWED", "local-a")


def test_local_metrics_are_bounded_safe_aggregates_for_streaming_ttft(monkeypatch) -> None:
    _enable(monkeypatch)
    clock = Clock()
    metrics = local_models.LocalInferenceMetrics(clock=clock, sample_limit=4)
    monkeypatch.setattr(local_models, "_metrics", metrics)

    def send(_payload):
        clock.advance(0.1)
        yield ""
        clock.advance(0.2)
        yield "hello"
        clock.advance(0.3)
        yield " world"

    assert list(local_models.local_inference({"model": "local-a", "stream": True}, send)) == ["", "hello", " world"]
    snapshot = local_models.metrics_snapshot()
    assert snapshot["request_total"] == 1
    assert snapshot["completed_total"] == 1
    assert snapshot["ttft_samples"] == 1
    assert snapshot["ttft_ms_p50"] == 300.0
    assert snapshot["output_tokens_per_second_p50"] is None
    assert all("model" not in key and "endpoint" not in key for key in snapshot)


def test_local_metrics_only_accept_valid_nonstream_usage_and_preserve_cancel(monkeypatch) -> None:
    _enable(monkeypatch)
    clock = Clock()
    metrics = local_models.LocalInferenceMetrics(clock=clock, sample_limit=4)
    monkeypatch.setattr(local_models, "_metrics", metrics)

    def send(_payload):
        clock.advance(2)
        yield {"usage": {"completion_tokens": 8}}

    assert list(local_models.local_inference({"model": "local-a"}, send))
    stopped = Event()
    stopped.set()
    assert list(local_models.local_inference({"model": "local-a"}, lambda _payload: iter(["never"]), stopped)) == []
    snapshot = local_models.metrics_snapshot()
    assert snapshot["output_rate_samples"] == 1
    assert snapshot["output_tokens_per_second_p50"] == 4.0
    assert snapshot["canceled_total"] == 1


def test_local_metrics_count_errors_without_recording_prompt_or_provider_error(monkeypatch) -> None:
    _enable(monkeypatch)
    metrics = local_models.LocalInferenceMetrics(sample_limit=4)
    monkeypatch.setattr(local_models, "_metrics", metrics)

    def send(_payload):
        raise RuntimeError("Bearer secret and private prompt")
        yield None

    with pytest.raises(RuntimeError):
        list(local_models.local_inference({"model": "local-a", "messages": ["private"]}, send))
    snapshot = local_models.metrics_snapshot()
    assert snapshot["error_total"] == 1
    assert "secret" not in str(snapshot).lower()
    assert "prompt" not in str(snapshot).lower()


def test_nonstream_single_result_is_completed_when_consumer_uses_next(monkeypatch) -> None:
    _enable(monkeypatch)
    metrics = local_models.LocalInferenceMetrics(sample_limit=4)
    monkeypatch.setattr(local_models, "_metrics", metrics)

    result = next(local_models.local_inference(
        {"model": "local-a"}, lambda _payload: iter([{"usage": {"completion_tokens": 1}}]),
    ))
    assert result["usage"]["completion_tokens"] == 1
    assert local_models.metrics_snapshot()["completed_total"] == 1


def test_nonstream_next_never_counts_as_a_cancel(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(local_models, "_metrics", local_models.LocalInferenceMetrics())
    response = next(local_models.local_inference(
        {"model": "local-a"}, lambda body: iter([{"usage": {"completion_tokens": 3}}]),
    ))
    assert response
    assert local_models.metrics_snapshot()["canceled_total"] == 0
