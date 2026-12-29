"""WP26 transfer checks use only temporary files, never a Docker daemon or SSH."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import stat
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import dev_data_smoke, dev_snapshot, dev_source_sync


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "echobot-web-mobile"
    root.mkdir()
    (root / "data").mkdir()
    (root / "data" / "fixture").write_bytes(b"leave me unchanged")
    (root / "compose.yaml").write_text(
        "services:\n  app:\n    volumes:\n      - /old/source:/source:ro\n"
        "      - /persistent/data:/app/.echobot\n"
    )
    (root / "compose.yaml").chmod(0o640)
    return root


def source_tar():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as output:
        item = tarfile.TarInfo("echobot/__main__.py")
        item.size = 4
        output.addfile(item, io.BytesIO(b"pass"))
    buf.seek(0)
    return buf


def contents(root: Path):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize("free", [0, 3, 10_000_000])
def test_preflight_never_writes_even_when_ready(project, monkeypatch, free):
    original = contents(project)
    monkeypatch.setattr(dev_snapshot.shutil, "disk_usage", lambda path: SimpleNamespace(free=free))
    report = dev_snapshot.preflight(project, 1000, 2)
    assert report["available_bytes"] == free
    assert report["required_bytes"] >= 1000
    assert report["ready"] == (free == 10_000_000)
    assert contents(project) == original


def test_insufficient_space_blocks_stream_and_snapshot(project, monkeypatch):
    original = contents(project)
    stream = source_tar()
    monkeypatch.setattr(dev_snapshot.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(OSError):
        dev_snapshot.stage_source(project, 1000, 2, stream)
    assert stream.tell() == 0 and contents(project) == original


def test_candidate_fsync_failure_does_not_truncate_compose(project, monkeypatch):
    original = (project / "compose.yaml").read_bytes()
    monkeypatch.setattr(dev_snapshot.os, "fsync", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):
        dev_snapshot.stage_source(project, 4, 3, source_tar())
    assert (project / "compose.yaml").read_bytes() == original
    assert (project / "data" / "fixture").read_bytes() == b"leave me unchanged"


def test_snapshot_preserves_backup_permissions_and_bind_mount(project):
    compose = project / "compose.yaml"
    original = compose.read_bytes()
    snapshot, backup = dev_snapshot.stage_source(project, 4, 3, source_tar())
    assert backup.read_bytes() == original
    assert stat.S_IMODE(compose.stat().st_mode) == 0o640
    assert compose.read_bytes() == original.replace(b"/old/source", os.fsencode(snapshot))
    assert (snapshot / "echobot" / "__main__.py").read_bytes() == b"pass"
    assert (project / "data" / "fixture").read_bytes() == b"leave me unchanged"


def test_ambiguous_mount_stops_before_snapshot(project):
    compose = project / "compose.yaml"
    compose.write_bytes(compose.read_bytes() * 2)
    original = contents(project)
    with pytest.raises(ValueError):
        dev_snapshot.stage_source(project, 4, 3, source_tar())
    assert contents(project) == original


@pytest.mark.parametrize("check_only,ready", [(True, True), (True, False), (False, False)])
def test_local_client_does_not_open_an_upload_without_capacity(project, monkeypatch, check_only, ready):
    (project / "README.md").write_text("fixture")
    monkeypatch.setattr(dev_source_sync, "__file__", str(project / "scripts" / "dev_source_sync.py"))
    monkeypatch.setattr(dev_source_sync, "source_files", lambda root: ["README.md"])
    monkeypatch.setattr(dev_source_sync, "check_remote", lambda *args: {
        "ready": ready, "available_bytes": int(ready) * 1024, "required_bytes": 500,
    })
    popen = Mock(side_effect=AssertionError("started an upload"))
    monkeypatch.setattr(dev_source_sync.subprocess, "Popen", popen)
    if ready:
        dev_source_sync.main(["--check"])
    else:
        with pytest.raises(SystemExit) as ex:
            dev_source_sync.main(["--check"] if check_only else [])
        assert ex.value.code == 2
    popen.assert_not_called()


@pytest.mark.parametrize("exists", [True, False])
def test_smoke_read_only_never_creates_a_session(monkeypatch, exists):
    monkeypatch.setenv("ECHOBOT_DEV_API_URL", "http://127.0.0.1:18767")
    fixture = {"name": "wp26-m4-integration"}
    requests = []

    def fake_open(request, timeout):
        requests.append(request.get_method())
        result = ([fixture] if exists else []) if request.full_url.endswith("/sessions") else fixture
        response = io.BytesIO(json.dumps(result, ensure_ascii=False).encode())
        response.status = 200
        return response

    monkeypatch.setattr(dev_data_smoke, "urlopen", fake_open)
    if exists:
        dev_data_smoke.main(["--read-only"])
    else:
        with pytest.raises(SystemExit):
            dev_data_smoke.main(["--read-only"])
    assert requests and set(requests) == {"GET"}


@pytest.mark.parametrize("size,count", [(5, 3), (4, 4)])
def test_partial_snapshot_never_repoints_compose(project, size, count):
    original = (project / "compose.yaml").read_bytes()
    with pytest.raises(ValueError):
        dev_snapshot.stage_source(project, size, count, source_tar())
    assert (project / "compose.yaml").read_bytes() == original


def test_concurrent_edit_during_snapshot_is_preserved(project, monkeypatch):
    compose = project / "compose.yaml"
    external = compose.read_bytes() + b"# concurrent update\\n"
    extract = tarfile.TarFile.extractall

    def change_target(*args, **kwargs):
        extract(*args, **kwargs)
        compose.write_bytes(external)

    monkeypatch.setattr(tarfile.TarFile, "extractall", change_target)
    with pytest.raises(RuntimeError):
        dev_snapshot.stage_source(project, 4, 3, source_tar())
    assert compose.read_bytes() == external
