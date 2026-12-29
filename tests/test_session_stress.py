"""Exercise the same acceptance harness on small data on every CI run."""
import pytest

from scripts.session_stress import measure_history, measure_listing, measure_switches


@pytest.mark.parametrize("backend", ["jsonl", "sqlite"])
def test_stress_matrix(backend):
    listing = measure_listing(backend, 123, 3)
    assert listing["rows"] == 50 and listing["trials"] == 3
    assert listing["bytes"] < 12 * 1024
    assert measure_history(backend, 144, 3)["messages"] == 144
    assert measure_switches(backend, 6)["switches"] == 6
