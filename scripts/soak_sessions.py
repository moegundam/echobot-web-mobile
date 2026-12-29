#!/usr/bin/env python3
"""Bounded, synthetic session soak against FastAPI and its JSONL store only.

The command always creates a disposable workspace.
It never calls a real model provider, network service, or production endpoint.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
from time import monotonic, sleep
from typing import Any, Sequence
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONCURRENCY = (5, 10, 20)
DEFAULT_OWNERS = 20


class SoakFailure(AssertionError):
    """A synthetic durability, isolation, or transport invariant failed."""


def _imports():
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    tests = ROOT / "tests"
    if str(tests) not in sys.path:
        sys.path.insert(0, str(tests))
    from fastapi.testclient import TestClient
    from echobot.app import create_app
    from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
    from echobot.runtime.bootstrap import RuntimeOptions
    from test_app_api import build_test_context, build_test_tts_service
    return TestClient, create_app, DEFAULT_TRUSTED_USER_HEADER, RuntimeOptions, build_test_context, build_test_tts_service


@contextmanager
def _synthetic_app(workspace: Path):
    TestClient, create_app, header, options_type, context_builder, tts_builder = _imports()
    env = {
        "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
        "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
        "ECHOBOT_ADMIN_ALLOWLIST": "soak-admin@example.test",
    }
    with patch.dict(os.environ, env, clear=False):
        app = create_app(
            runtime_options=options_type(
                workspace=workspace,
                no_tools=True,
                no_skills=True,
                no_memory=True,
                no_heartbeat=True,
            ),
            channel_config_path=workspace / ".echobot" / "channels.json",
            context_builder=context_builder,
            tts_service_builder=tts_builder,
        )
        with TestClient(app) as client:
            yield client, header


def _headers(header: str, owner: int) -> dict[str, str]:
    return {header: f"soak-owner-{owner:02d}@example.test"}


def _peak_rss_bytes() -> int:
    value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return value if sys.platform == "darwin" else value * 1024


def _rss_bytes() -> int:
    """Resident bytes now. A high-water mark cannot demonstrate reclamation."""
    if sys.platform.startswith("linux"):
        pages = Path("/proc/self/statm").read_text().split()[1]
        return int(pages) * os.sysconf("SC_PAGE_SIZE")
    return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())])) * 1024


def _percentile(values: Sequence[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))], 3)


def _latency_summary(values: Sequence[float]) -> dict[str, float | int]:
    return {
        "count": len(values),
        "median": round(statistics.median(values), 3) if values else 0.0,
        "p95": _percentile(values, 0.95),
        "max": round(max(values), 3) if values else 0.0,
    }


def _write_one(client: Any, header: str, owner: int, sequence: int) -> tuple[int, str, float]:
    session_name = f"current-{owner:02d}"
    token = f"soak:{owner:02d}:{sequence:08d}"
    started = monotonic()
    response = client.post(
        "/api/chat",
        headers=_headers(header, owner),
        json={"session_name": session_name, "prompt": token},
    )
    elapsed_ms = (monotonic() - started) * 1000
    if response.status_code != 200:
        raise SoakFailure(f"write {token} returned HTTP {response.status_code}: {response.text[:200]}")
    if response.json().get("response") != "pong":
        raise SoakFailure(f"write {token} returned an unexpected fake response")
    return owner, token, elapsed_ms


def _prepare(client: Any, header: str, owner_count: int) -> None:
    for owner in range(owner_count):
        headers = _headers(header, owner)
        for name in (f"legacy-{owner:02d}", f"current-{owner:02d}"):
            response = client.post("/api/sessions", headers=headers, json={"name": name})
            if response.status_code != 200:
                raise SoakFailure(f"could not create {name}: HTTP {response.status_code}")


def _validate(client: Any, header: str, expected: dict[int, list[str]], owner_count: int) -> int:
    checks = 0
    for owner in range(owner_count):
        expected_tokens = expected.get(owner, [])
        headers = _headers(header, owner)
        legacy = client.get(f"/api/sessions/legacy-{owner:02d}", headers=headers)
        current = client.get(f"/api/sessions/current-{owner:02d}", headers=headers)
        if legacy.status_code != 200 or legacy.json().get("history"):
            raise SoakFailure(f"legacy continuity failed for owner {owner}")
        if current.status_code != 200:
            raise SoakFailure(f"current session missing for owner {owner}")
        history = current.json().get("history", [])
        user_tokens = [row.get("content") for row in history if row.get("role") == "user"]
        assistant_tokens = [row.get("content") for row in history if row.get("role") == "assistant"]
        if Counter(user_tokens) != Counter(expected_tokens):
            raise SoakFailure(f"message loss or duplicate for owner {owner}")
        if len(assistant_tokens) != len(expected_tokens) or any(token != "pong" for token in assistant_tokens):
            raise SoakFailure(f"assistant continuity failed for owner {owner}")
        other = (owner + 1) % owner_count
        foreign = client.get(f"/api/sessions/current-{owner:02d}", headers=_headers(header, other))
        if foreign.status_code != 404:
            raise SoakFailure(f"cross-owner session exposure from owner {owner} to {other}")
        checks += 1
    return checks


def run_soak(
    *,
    seconds: float = 2 * 60 * 60,
    interval: float = 30.0,
    workspace: Path | None = None,
    concurrency_levels: Sequence[int] = DEFAULT_CONCURRENCY,
    owner_count: int = DEFAULT_OWNERS,
) -> dict[str, Any]:
    """Run a finite local soak and return a JSON-safe acceptance report.

    All write tokens are unique. The final read proves each is present exactly once
    in its own owner's JSONL-backed session and inaccessible to every next owner.
    """
    if seconds <= 0 or interval <= 0 or owner_count < 2 or not concurrency_levels:
        raise ValueError("seconds and interval must be positive; need at least two owners and one concurrency level")
    levels = tuple(int(level) for level in concurrency_levels)
    if any(level < 1 or level > owner_count for level in levels):
        raise ValueError("each concurrency level must be between 1 and owner_count")
    workspace_context = None
    if workspace is None:
        workspace_context = tempfile.TemporaryDirectory(prefix="echobot-soak-")
        workspace = Path(workspace_context.__enter__())
    else:
        workspace = Path(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        if any(workspace.iterdir()):
            raise ValueError("soak requires an empty test workspace")
    expected: dict[int, list[str]] = defaultdict(list)
    latencies: list[float] = []
    rss_samples: list[dict[str, int | float]] = []
    errors: list[str] = []
    started = monotonic()
    next_checkpoint = 2 * 60 * 60
    sequence = 0
    try:
        with _synthetic_app(workspace) as (client, header):
            _prepare(client, header, owner_count)
            deadline = started + seconds
            while True:
                for level in levels:
                    with ThreadPoolExecutor(max_workers=level) as workers:
                        futures = [workers.submit(_write_one, client, header, owner, sequence + owner) for owner in range(level)]
                        for future in as_completed(futures):
                            owner, token, elapsed_ms = future.result()
                            expected[owner].append(token)
                            latencies.append(elapsed_ms)
                    sequence += level
                    rss_samples.append({"elapsed_seconds": round(monotonic() - started, 3), "rss_bytes": _rss_bytes()})
                elapsed = monotonic() - started
                if elapsed >= next_checkpoint:
                    _validate(client, header, expected, owner_count)
                    print(json.dumps({"kind": "echobot-session-soak-checkpoint", "elapsed_seconds": round(elapsed, 3), "writes": len(latencies), "latency_ms": _latency_summary(latencies), "rss_bytes": rss_samples[-1]["rss_bytes"]}, ensure_ascii=False, sort_keys=True), flush=True)
                    next_checkpoint += 2 * 60 * 60
                if monotonic() >= deadline:
                    break
                remaining = min(interval, max(0.0, deadline - monotonic()))
                if remaining:
                    sleep(remaining)
            checks = _validate(client, header, expected, owner_count)
        report = {
            "kind": "echobot-session-soak-final",
            "status": "passed",
            "elapsed_seconds": round(monotonic() - started, 3),
            "owners": owner_count,
            "concurrency_levels": list(levels),
            "writes": len(latencies),
            "cross_owner_checks": checks,
            "latency_ms": _latency_summary(latencies),
            "rss_bytes": {
                "samples": rss_samples,
                "peak": _peak_rss_bytes(),
                "delta": rss_samples[-1]["rss_bytes"] - rss_samples[0]["rss_bytes"],
            },
            "errors": errors,
        }
        return report
    except BaseException as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
        raise SoakFailure("; ".join(errors)) from exc
    finally:
        if workspace_context is not None:
            workspace_context.__exit__(None, None, None)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=2 * 60 * 60)
    parser.add_argument("--interval", type=float, default=30.0)
    return parser.parse_args()


if __name__ == "__main__":
    arguments = parse_args()
    try:
        result = run_soak(seconds=arguments.seconds, interval=arguments.interval)
        samples = result["rss_bytes"].pop("samples")
        result["rss_bytes"]["resident_samples"] = samples[::max(1, len(samples) // 24)] + samples[-1:]
        print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
    except SoakFailure as exc:
        print(json.dumps({"kind": "echobot-session-soak-final", "status": "failed", "error": str(exc)}, ensure_ascii=False, sort_keys=True), flush=True)
        raise SystemExit(1)
