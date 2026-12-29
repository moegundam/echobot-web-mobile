"""Repeatable, offline HTTP scale measurements with synthetic users and messages."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
from math import ceil
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


@contextmanager
def _client(backend):
    root = Path(__file__).resolve().parents[1]
    for path in (root, root / "tests"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    from test_session_efficiency import session_client
    with TemporaryDirectory(prefix="echobot-scale-") as tmp, session_client(Path(tmp), backend) as pair:
        yield pair


def _seed(store, backend, size):
    rows = ((f"bench-{i:05}", f"2026-09-15T12:12:12.{i:06}+00:00") for i in range(size))
    if backend == "sqlite":
        with store.transaction() as db:
            db.executemany("INSERT INTO sessions(name,updated_at,metadata_json) VALUES (?,?,'{}')", rows)
        return
    store.base_dir.mkdir(parents=True, exist_ok=True)
    for name, stamp in rows:
        data = dict(type="session", name=name, updated_at=stamp, compressed_summary="", metadata={})
        (store.base_dir / (name + ".jsonl")).write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")


def _times(values):
    return {"p50_ms": round(median(values), 3), "p95_ms": round(sorted(values)[ceil(len(values) * .95) - 1], 3)}


def _measure(client, url, trials):
    times = []
    for i in range(trials + 1):
        start = perf_counter()
        response = client.get(url)
        times.append((perf_counter() - start) * 1000)
        response.raise_for_status()
        data = response.json()
        if "history" in data:
            # Each read issues fresh opaque cursors. Compare all other data.
            if not data.pop("revision") or (data.pop("before") is None and data["message_count"] > 60):
                raise AssertionError("Missing history revision or cursor")
        if i == 0:
            first = data
        elif data != first:
            raise AssertionError("Contents or order changed between reads")
    canonical = json.dumps(first, ensure_ascii=False, sort_keys=True).encode()
    return first, dict(
        bytes=len(response.content), sha256=hashlib.sha256(canonical).hexdigest(), cold_ms=round(times[0], 3),
        trials=trials, **_times(times[1:]),
    )


def measure_listing(backend, size, trials=11):
    with _client(backend) as (client, store):
        _seed(store, backend, size)
        data, metrics = _measure(client, "/api/admin/sessions", trials)
        names = [item["name"] for item in data["items"]]
        expected = [f"bench-{size-i-1:05}" for i in range(min(50, size))]
        if names != expected or data["total"] != size:
            raise AssertionError("Incomplete session list")
        return dict(backend=backend, size=size, rows=len(names), **metrics)


def measure_history(backend, messages, trials=11):
    with _client(backend) as (client, store):
        from echobot.models import LLMMessage
        from scripts.guided_benchmark import _seed_long_session
        _seed_long_session(store, LLMMessage, messages)
        url = "/api/sessions/benchmark-history/history?limit=60"
        data, metrics = _measure(client, url, trials)
        expected = [f"{i:05}" for i in range(max(0, messages - 60), messages)]
        if data["message_count"] != messages or [row["content"][:5] for row in data["history"]] != expected:
            raise AssertionError("Long history tail is inconsistent")
        return dict(backend=backend, messages=messages, **metrics)


def measure_switches(backend, count):
    with _client(backend) as (client, _):
        roles, names = ("bench-a", "bench-b"), ("one", "two")
        for role, name in zip(roles, names):
            client.post("/api/character-profiles", json={"name": role, "prompt": "Demo"}).raise_for_status()
            client.post("/api/sessions", json={"name": name}).raise_for_status()
        times = []
        for n in range(count):
            name, role = names[n % 2], roles[(n // 2) % 2]
            start = perf_counter()
            active = client.put("/api/sessions/current", json={"name": name})
            changed = client.put(f"/api/sessions/{name}/role", json={"role_name": role})
            times.append((perf_counter() - start) * 1000)
            active.raise_for_status()
            changed.raise_for_status()
            if active.json()["name"] != name or changed.json()["role_name"] != role or changed.json()["name"] != name:
                raise AssertionError("Unexpected role or session")
        return dict(backend=backend, switches=count, **_times(times))


if __name__ == "__main__":
    for storage in ("jsonl", "sqlite"):
        for scale in (1000, 10000, 50000):
            print(json.dumps(measure_listing(storage, scale), ensure_ascii=False), flush=True)
        print(json.dumps(measure_history(storage, 100000), ensure_ascii=False), flush=True)
        print(json.dumps(measure_switches(storage, 1000), ensure_ascii=False), flush=True)
