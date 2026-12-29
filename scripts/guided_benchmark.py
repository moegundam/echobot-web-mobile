#!/usr/bin/env python3
"""Measure EchoBot's guided-admin baseline with synthetic, isolated data only."""

from __future__ import annotations

import argparse
import gc
import json
import statistics
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
SOURCE_SUFFIXES = {".css", ".html", ".js", ".mjs", ".py"}


def source_metrics(root: Path, *, largest: int = 10) -> dict[str, Any]:
    """Return stable source-size facts without examining generated files."""
    records: list[dict[str, Any]] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in SOURCE_SUFFIXES:
            continue
        if any(part in {".git", ".venv", "dist", "node_modules", "vendor", "__pycache__"} for part in path.parts):
            continue
        data = path.read_bytes()
        records.append({
            "path": path.relative_to(root).as_posix(),
            "bytes": len(data),
            "lines": len(data.splitlines()),
        })
    records.sort(key=lambda item: (-item["lines"], item["path"]))
    return {
        "files": len(records),
        "lines": sum(item["lines"] for item in records),
        "largest_by_lines": records[:largest],
    }


def median(values: list[float]) -> float:
    if not values:
        raise ValueError("A benchmark needs at least one sample")
    return round(float(statistics.median(values)), 3)


def _import_test_factory():
    tests = ROOT / "tests"
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if str(tests) not in sys.path:
        sys.path.insert(0, str(tests))
    from test_session_efficiency import make_app
    from echobot.models import LLMMessage
    return make_app, LLMMessage


def _seed_long_session(store: Any, message_type: Any, message_count: int) -> None:
    session = store.create_session("benchmark-history")
    session.history = [
        message_type(role="user" if index % 2 == 0 else "assistant", content=f"{index:05d}" + " 合成對話" * 15)
        for index in range(message_count)
    ]
    store.save_session(session)


def _measure_history_once(make_app: Any, message_type: Any, message_count: int) -> dict[str, float]:
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory(prefix="echobot-guided-benchmark-") as temporary:
        workspace = Path(temporary)
        with TestClient(make_app(workspace)) as client:
            _seed_long_session(client.app.state.runtime.context.session_store, message_type, message_count)
            gc.collect()
            tracemalloc.start()
            started = time.perf_counter()
            response = client.get("/api/sessions/benchmark-history/history", params={"limit": 60})
            elapsed_ms = (time.perf_counter() - started) * 1000
            peak_bytes = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            response.raise_for_status()
            payload = response.json()
            if len(payload["history"]) != 60 or payload["message_count"] != message_count:
                raise AssertionError("Synthetic history response did not preserve the requested first page")
            return {
                "time_ms": elapsed_ms,
                "response_bytes": float(len(response.content)),
                "peak_mib": peak_bytes / 1024 / 1024,
            }


def _measure_session_list_once(make_app: Any, session_count: int) -> dict[str, float]:
    from fastapi.testclient import TestClient

    with tempfile.TemporaryDirectory(prefix="echobot-guided-benchmark-") as temporary:
        workspace = Path(temporary)
        with TestClient(make_app(workspace)) as client:
            store = client.app.state.runtime.context.session_store
            for index in range(session_count):
                store.create_session(f"benchmark-{index:05d}")
            started = time.perf_counter()
            response = client.get("/api/sessions")
            elapsed_ms = (time.perf_counter() - started) * 1000
            response.raise_for_status()
            payload = response.json()
            if len(payload) != session_count:
                raise AssertionError("Synthetic session list omitted a created session")
            return {"time_ms": elapsed_ms, "response_bytes": float(len(response.content))}


def _summarize(samples: list[dict[str, float]]) -> dict[str, float]:
    return {key: median([sample[key] for sample in samples]) for key in samples[0]}


def run_benchmark(*, trials: int = 3, message_count: int = 10_002, session_count: int = 100) -> dict[str, Any]:
    """Run a bounded local benchmark and return JSON-safe, median measurements."""
    if trials < 1 or message_count < 60 or session_count < 0:
        raise ValueError("trials must be positive, message_count must be at least 60, and session_count cannot be negative")
    make_app, message_type = _import_test_factory()
    history = [_measure_history_once(make_app, message_type, message_count) for _ in range(trials)]
    session_list = [_measure_session_list_once(make_app, session_count) for _ in range(trials)]
    return {
        "kind": "echobot-guided-admin-baseline",
        "source": source_metrics(ROOT / "echobot"),
        "synthetic": {
            "history_messages": message_count,
            "history_page_size": 60,
            "session_count": session_count,
            "trials": trials,
        },
        "history_first_page": _summarize(history),
        "session_list": _summarize(session_list),
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--message-count", type=int, default=10_002)
    parser.add_argument("--session-count", type=int, default=100)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    print(json.dumps(
        run_benchmark(
            trials=arguments.trials,
            message_count=arguments.message_count,
            session_count=arguments.session_count,
        ),
        ensure_ascii=False,
        sort_keys=True,
    ))
