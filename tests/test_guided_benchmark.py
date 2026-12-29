from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("guided_benchmark", ROOT / "scripts" / "guided_benchmark.py")
assert SPEC and SPEC.loader
benchmark = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(benchmark)


def test_source_metrics_are_stable_and_ignore_generated_files(tmp_path):
    (tmp_path / "app.py").write_text("one\ntwo\n")
    (tmp_path / "page.js").write_text("one\n")
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "generated.js").write_text("skip\n" * 10)

    result = benchmark.source_metrics(tmp_path)

    assert result["files"] == 2
    assert result["lines"] == 3
    assert [item["path"] for item in result["largest_by_lines"]] == ["app.py", "page.js"]


def test_median_and_bounds_are_deterministic():
    assert benchmark.median([1, 3, 2]) == 2.0
    with pytest.raises(ValueError):
        benchmark.median([])
    with pytest.raises(ValueError):
        benchmark.run_benchmark(trials=0)
    with pytest.raises(ValueError):
        benchmark.run_benchmark(message_count=59)


def test_first_history_page_stays_bounded_with_ten_thousand_messages(request):
    results = benchmark.run_benchmark(trials=3)
    history = results["history_first_page"]
    metrics = {
        "messages": results["synthetic"]["history_messages"],
        "rows": results["synthetic"]["history_page_size"],
        "trials": results["synthetic"]["trials"],
        **history,
    }
    request.node.user_properties.extend(metrics.items())
    print("history medians", metrics)
    assert metrics["messages"] == 10_002 and metrics["rows"] == 60
    assert history["response_bytes"] <= 24 * 1024
    assert history["peak_mib"] <= 2, metrics
