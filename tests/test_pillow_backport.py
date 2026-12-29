"""Unit checks for the narrowly scoped Pillow source backport builder."""
from __future__ import annotations

from pathlib import Path
import runpy


ROOT = Path(__file__).resolve().parents[1]
BACKPORT = runpy.run_path(str(ROOT / ".ci" / "pillow_backport.py"))


def test_backport_record_is_specific_to_the_published_advisory() -> None:
    record = BACKPORT["_record"]()
    assert record["version"] == "13.0.0"
    assert record["advisory"] == "CVE-2026-137940"
    assert record["upstream_commit"] == "f1d7ae17507a9131ee5f7599dd045a6ef4d40e08"
    assert len(record["source_sha256"]) == 64
    assert len(record["patched_source_sha256"]) == 64


def test_backport_replaces_only_the_expected_upstream_macros(tmp_path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    target = source / "_imagingmath.c"
    target.write_bytes(b"prefix\n" + BACKPORT["OLD_MACROS"] + b"suffix\n")

    assert BACKPORT["_patched_source"](tmp_path) == target
    patched = target.read_bytes()
    assert BACKPORT["OLD_MACROS"] not in patched
    assert BACKPORT["NEW_MACROS"] in patched


def test_runtime_build_tracks_the_backport_and_checks_all_variants():
    inputs = runpy.run_path(str(ROOT / ".ci" / "runtime-checks.py"))["FILES"]
    assert ".ci/pillow_backport.py" in inputs
    assert "security/pillow-backport.json" in inputs
    builder = (ROOT / "Dockerfile").read_text().split("FROM python-base AS builder")[1]
    assert "python .ci/pillow_backport.py verify" in builder.split("FROM python-base AS runtime-assets")[0]


def test_backport_rejects_unexpected_source(tmp_path):
    import pytest

    source = tmp_path / "src"
    source.mkdir()
    target = source / "_imagingmath.c"
    target.write_bytes(b"changed")
    with pytest.raises(ValueError, match="Unexpected upstream"):
        BACKPORT["_patched_source"](tmp_path)
    assert target.read_bytes() == b"changed"


def test_tampered_binary_fails_before_loading_native_code(tmp_path, monkeypatch):
    import json
    import pytest

    target = tmp_path / "example.so"
    target.write_bytes(b"corrupt fixture")
    metadata = {**BACKPORT["_record"](), "extension_sha256": "0" * 64}
    (tmp_path / "_echobot_pillow_backport.json").write_text(json.dumps(metadata, ensure_ascii=False))
    namespace = BACKPORT["verify"].__globals__
    monkeypatch.setitem(namespace, "_pillow_package", lambda: tmp_path)
    monkeypatch.setitem(namespace, "_extension_target", lambda package: target)
    monkeypatch.setitem(namespace, "_verify_behavior", lambda path: pytest.fail("unsafe import"))
    with pytest.raises(ValueError, match="provenance"):
        BACKPORT["verify"]()
