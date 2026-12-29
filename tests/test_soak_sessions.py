from __future__ import annotations

from scripts.soak_sessions import run_soak


def test_short_soak_keeps_synthetic_owner_histories_isolated(tmp_path):
    report = run_soak(
        seconds=0.01,
        interval=0.001,
        workspace=tmp_path,
        concurrency_levels=(2,),
        owner_count=3,
    )

    assert report["status"] == "passed"
    assert report["owners"] == 3
    assert report["writes"] >= 2
    assert report["errors"] == []
    assert report["cross_owner_checks"] == 3
    assert report["latency_ms"]["count"] == report["writes"]
    assert report["rss_bytes"]["samples"]


def test_soak_rejects_an_unbounded_or_empty_configuration(tmp_path):
    for seconds, interval in ((0, 1), (1, 0)):
        try:
            run_soak(seconds=seconds, interval=interval, workspace=tmp_path)
        except ValueError:
            continue
        raise AssertionError("invalid soak bounds must fail explicitly")
