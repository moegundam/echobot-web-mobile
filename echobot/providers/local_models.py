"""Opt-in routing for one operator-managed, private OpenAI-compatible service."""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import os
from threading import Condition, Event
from time import monotonic
from typing import Any, TypeVar
from urllib.error import HTTPError
from urllib.parse import urlsplit

T = TypeVar("T")


class LocalInferenceMetrics:
    """Bounded, process-local latency aggregates without request identifiers."""

    def __init__(self, *, clock: Callable[[], float] = monotonic, sample_limit: int = 256) -> None:
        self._clock = clock
        self._sample_limit = max(1, int(sample_limit))
        self._condition = Condition()
        self._counts = {
            "request_total": 0, "completed_total": 0, "error_total": 0,
            "canceled_total": 0, "rejected_total": 0, "fallback_total": 0,
        }
        self._wait_ms: deque[float] = deque(maxlen=self._sample_limit)
        self._latency_ms: deque[float] = deque(maxlen=self._sample_limit)
        self._ttft_ms: deque[float] = deque(maxlen=self._sample_limit)
        self._output_rates: deque[float] = deque(maxlen=self._sample_limit)

    def record(self, *, wait_seconds: float | None = None, latency_seconds: float | None = None,
               ttft_seconds: float | None = None, output_rate: float | None = None,
               completed: bool = False, error: bool = False, canceled: bool = False,
               rejected: bool = False, fallback: bool = False) -> None:
        with self._condition:
            self._counts["request_total"] += 1
            for key, value in (("completed_total", completed), ("error_total", error),
                               ("canceled_total", canceled), ("rejected_total", rejected),
                               ("fallback_total", fallback)):
                if value:
                    self._counts[key] += 1
            self._append_ms(self._wait_ms, wait_seconds)
            self._append_ms(self._latency_ms, latency_seconds)
            self._append_ms(self._ttft_ms, ttft_seconds)
            if output_rate is not None and output_rate >= 0:
                self._output_rates.append(float(output_rate))

    def snapshot(self) -> dict[str, int | float | None]:
        with self._condition:
            result: dict[str, int | float | None] = dict(self._counts)
            result.update({
                "wait_samples": len(self._wait_ms), "latency_samples": len(self._latency_ms),
                "ttft_samples": len(self._ttft_ms), "output_rate_samples": len(self._output_rates),
                "wait_ms_p50": _percentile(self._wait_ms, 50), "wait_ms_p95": _percentile(self._wait_ms, 95),
                "latency_ms_p50": _percentile(self._latency_ms, 50), "latency_ms_p95": _percentile(self._latency_ms, 95),
                "ttft_ms_p50": _percentile(self._ttft_ms, 50), "ttft_ms_p95": _percentile(self._ttft_ms, 95),
                "output_tokens_per_second_p50": _percentile(self._output_rates, 50),
                "output_tokens_per_second_p95": _percentile(self._output_rates, 95),
            })
            total = int(result["request_total"])
            result["error_rate"] = round(int(result["error_total"]) / total, 6) if total else None
            return result

    def now(self) -> float:
        return self._clock()

    @staticmethod
    def _append_ms(target: deque[float], seconds: float | None) -> None:
        if seconds is not None and seconds >= 0:
            target.append(round(seconds * 1000, 3))


def _percentile(samples: deque[float], percentile: int) -> float | None:
    if not samples:
        return None
    ordered = sorted(samples)
    index = round((len(ordered) - 1) * percentile / 100)
    return ordered[index]


class QueueBusy(RuntimeError):
    pass


class InferenceQueue:
    """One process-wide FIFO shared by chat, streaming requests and probes."""

    def __init__(self, capacity: int, waiting_limit: int, timeout: float):
        self.capacity = capacity
        self.waiting_limit = waiting_limit
        self.timeout = timeout
        self._condition = Condition()
        self._waiting: deque[object] = deque()
        self._active = 0
        self._rejected = 0

    def snapshot(self) -> dict[str, int]:
        with self._condition:
            return {"active": self._active, "waiting": len(self._waiting),
                    "capacity": self.capacity, "rejected": self._rejected}

    @contextmanager
    def slot(self, stop: Event | None = None) -> Iterator[bool]:
        ticket = object()
        deadline = monotonic() + self.timeout
        acquired = False
        with self._condition:
            if self._active >= self.capacity and len(self._waiting) >= self.waiting_limit:
                self._rejected += 1
                raise QueueBusy("Local model queue is full")
            self._waiting.append(ticket)
            try:
                while stop is None or not stop.is_set():
                    if self._waiting[0] is ticket and self._active < self.capacity:
                        self._active += 1
                        acquired = True
                        break
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        self._rejected += 1
                        raise QueueBusy("Local model queue timed out")
                    self._condition.wait(min(remaining, 0.1) if stop else remaining)
            finally:
                self._waiting.remove(ticket)
                self._condition.notify_all()
        try:
            yield acquired
        finally:
            if acquired:
                with self._condition:
                    self._active -= 1
                    self._condition.notify_all()


local_queue = InferenceQueue(capacity=1, waiting_limit=4, timeout=15)
_metrics = LocalInferenceMetrics()


def local_endpoint() -> str:
    return os.environ.get("ECHOBOT_LOCAL_MODELS_URL", "").strip().rstrip("/")


def check_endpoint(base: str) -> None:
    parsed = urlsplit(base)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not parsed.path.endswith("/v1")):
        raise ValueError("Invalid private model endpoint")


def allowed_models() -> set[str]:
    return {m.strip() for m in os.environ.get("ECHOBOT_LOCAL_MODELS_ALLOWED", "").split(",") if m.strip()}


def metrics_snapshot() -> dict[str, int | float | None]:
    """Return process aggregates only.  No model, endpoint, request, or user data."""
    return _metrics.snapshot()


def fallback_for(model: str) -> str | None:
    try:
        mapping = json.loads(os.environ.get("ECHOBOT_LOCAL_MODEL_FALLBACKS", "{}"))
    except ValueError:
        return None
    if not isinstance(mapping, dict):
        return None
    target = mapping.get(model)
    allowed = allowed_models()
    if isinstance(target, str) and target != model and model in allowed and target in allowed:
        return target
    return None


def local_inference(
    payload: dict[str, Any],
    send: Callable[[dict[str, Any]], Iterator[T]],
    stop: Event | None = None,
    *,
    allow_fallback: bool = True,
) -> Iterator[T]:
    """Retry once on transient HTTP rejection, never replay tools or partial output."""
    model = str(payload.get("model", ""))
    track = bool(local_endpoint()) and model in allowed_models()
    started = _metrics.now() if track else monotonic()
    acquired_at: float | None = None
    first_text_at: float | None = None
    completed = False
    canceled = False
    errored = False
    rejected = False
    fallback_used = False
    usage_tokens: int | None = None
    fallback = fallback_for(model) if allow_fallback and not payload.get("tools") else None

    def responses():
        nonlocal fallback_used
        emitted = False
        try:
            for item in send(payload):
                emitted = True
                yield item
        except RuntimeError as exc:
            cause = exc.__cause__
            transient = isinstance(cause, HTTPError) and cause.code in (429, 502, 503, 504)
            if not transient or emitted or not fallback or (stop and stop.is_set()):
                raise
            fallback_used = True
            yield from send({**payload, "model": fallback})

    try:
        with local_queue.slot(stop) as ready:
            acquired_at = _metrics.now() if track else monotonic()
            if not ready:
                canceled = True
                return
            for item in responses():
                if stop and stop.is_set():
                    canceled = True
                    return
                if payload.get("stream"):
                    if track and first_text_at is None and _nonempty_chunk(item):
                        first_text_at = _metrics.now()
                else:
                    usage_tokens = _usage_tokens(item)
                    completed = True
                yield item
            completed = True
    except QueueBusy:
        rejected = True
        errored = True
        raise
    except GeneratorExit:
        # Non-streaming consumers stop after next() returns the final response.
        canceled = not completed
        raise
    except Exception:
        errored = True
        raise
    finally:
        if track:
            finished = _metrics.now()
            output_rate = None
            if completed and not payload.get("stream") and usage_tokens is not None and finished > started:
                output_rate = usage_tokens / (finished - started)
            _metrics.record(
                wait_seconds=(acquired_at - started) if acquired_at is not None else None,
                latency_seconds=finished - started,
                ttft_seconds=(first_text_at - started) if first_text_at is not None else None,
                output_rate=output_rate,
                completed=completed,
                error=errored,
                canceled=canceled,
                rejected=rejected,
                fallback=fallback_used,
            )


def _nonempty_chunk(item: Any) -> bool:
    if isinstance(item, str):
        return bool(item)
    if isinstance(item, bytes):
        return bool(item)
    if not isinstance(item, dict):
        return False
    choices = item.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return False
    delta = choices[0].get("delta")
    return isinstance(delta, dict) and bool(delta.get("content"))


def _usage_tokens(item: Any) -> int | None:
    if not isinstance(item, dict) or not isinstance(item.get("usage"), dict):
        return None
    tokens = item["usage"].get("completion_tokens")
    return tokens if type(tokens) is int and tokens > 0 else None
