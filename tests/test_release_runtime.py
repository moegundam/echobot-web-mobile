import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[1]


def release():
    return runpy.run_path(str(ROOT / ".ci" / "rootless-release.py"))


def test_compose_accepts_only_an_empty_default_network_configuration():
    verify = release()["verify_network"]
    for extra in ({}, {"ipam": {}}):
        verify({"default": {"name": "example_default", **extra}}, "example")
    for extra in ({"external": True}, {"ipam": {"driver": "other"}}, {"name": "unrelated"}):
        with pytest.raises(ValueError):
            verify({"default": {"name": "example_default", **extra}}, "example")


@pytest.mark.parametrize("host", ["", "unix:///var/run/docker.sock", "tcp://127.0.0.1:2375", "unix:///tmp/docker.sock"])
def test_refuse_unscoped_engines_before_docker_calls(monkeypatch, host):
    gate = release()
    monkeypatch.setenv("DOCKER_HOST", host)
    command = Mock(side_effect=AssertionError("must reject without invoking docker"))
    monkeypatch.setattr("subprocess.run", command)
    with pytest.raises(ValueError):
        gate["require_rootless"]()
    command.assert_not_called()


def test_runtime_evidence_is_bound_to_scanned_image_and_fails_on_high_or_critical(tmp_path):
    gate = release()
    digest = "sha256:" + "3" * 64
    report = {"Metadata": {"ImageID": digest}, "Results": [{"Type": "wolfi"}]}
    path = tmp_path / "scan.json"
    path.write_text(json.dumps(report, ensure_ascii=False))
    with pytest.raises(ValueError):
        gate["scan_summary"](path, "sha256:" + "0" * 64)
    assert gate["scan_summary"](path, digest) == {}
    for severity in ("HIGH", "CRITICAL"):
        report["Results"][0]["Vulnerabilities"] = [{"Severity": severity}]
        path.write_text(json.dumps(report, ensure_ascii=False))
        with pytest.raises(ValueError):
            gate["scan_summary"](path, digest)
    path.write_text("{}")
    with pytest.raises(ValueError):
        gate["scan_summary"](path, digest)
