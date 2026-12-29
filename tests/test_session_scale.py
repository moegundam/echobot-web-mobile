"""Exercise both real storage adapters with isolated, reproducible HTTP requests."""
import json
from statistics import median
from time import perf_counter
import tracemalloc

import pytest

from echobot.runtime.sqlite_sessions import SQLiteSessionStore
from test_session_efficiency import session_client


def _seed(store):
    rows = ((f"bench-{i:05}", f"2026-09-15T12:12:12.{i:06}+00:00") for i in range(10_000))
    if isinstance(store, SQLiteSessionStore):
        with store.transaction() as connection:
            connection.executemany(
                "INSERT INTO sessions(name,updated_at,metadata_json) VALUES (?,?,'{}')", rows,
            )
        return
    store.base_dir.mkdir(exist_ok=True, parents=True)
    for name, stamp in rows:
        row = dict(type="session", name=name, updated_at=stamp, compressed_summary="", metadata={})
        (store.base_dir / (name + ".jsonl")).write_text(json.dumps(row) + "\n", encoding="utf-8")


def _measure(client, path):
    start = perf_counter()
    response = client.get(path)
    elapsed = (perf_counter() - start) * 1000
    response.raise_for_status()
    return response, elapsed


@pytest.mark.parametrize("backend", ["jsonl", "sqlite"])
def test_first_admin_page_has_bounded_rows_transfer_and_memory(tmp_path, backend, request):
    with session_client(tmp_path, backend) as (client, store):
        _seed(store)
        url = "/api/admin/sessions"
        first, cold_ms = _measure(client, url)
        page = first.json()
        assert page["total"] == 10_000 and len(page["items"]) == 50
        assert page["items"][0]["name"] == "bench-09999"
        # Record medians. Runner contention must not fail a build on one slow sample.
        full_times, page_times = [], []
        for _ in range(3):
            full, full_ms = _measure(client, "/api/sessions")
            current, page_ms = _measure(client, url)
            assert current.json() == page
            full_times.append(full_ms)
            page_times.append(page_ms)
        rows = full.json()
        assert len(rows) == 10_000 and rows[:50] == page["items"]
        # Measure Python allocation separately so tracing does not skew timings.
        tracemalloc.start()
        try:
            warm = client.get(url)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert warm.json() == page
        metrics = {
            "full_rows": len(rows), "rows": len(page["items"]), "full_bytes": len(full.content),
            "bytes": len(first.content), "peak_mib": round(peak / (1024 ** 2), 3),
            "cold_ms": round(cold_ms, 3), "trials": len(page_times),
            "full_median_ms": round(median(full_times), 3), "page_median_ms": round(median(page_times), 3),
        }
        request.node.user_properties.extend(metrics.items())
        print(backend, metrics)
        assert metrics["bytes"] <= 12 * 1024 and metrics["bytes"] * 20 <= metrics["full_bytes"], metrics
        assert metrics["peak_mib"] <= (4 if backend == "jsonl" else 2), metrics
