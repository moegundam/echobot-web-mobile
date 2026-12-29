"""No active workspace: exercise real storage adapters on disposable, offline data."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter

from rc_baseline import ROOT, main_tree
from scripts.rehearse_recovery import rehearse, verify


def run_step(repo, root, phase):
    code = (ROOT / "tests/upgrade_fixture.py").read_text()
    env = dict(os.environ, ECHOBOT_SESSION_INDEX="0" if phase == "fallback" else "1")
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, "-c", code, str(root), phase], env=env, cwd=repo,
        text=True, timeout=40, capture_output=True,
    )
    assert result.returncode == 0, result.stderr[-1400:]
    return json.loads(result.stdout.splitlines()[-1])


def portable_files(root):
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file() and path.suffix in (".json", ".jsonl", ".bin")
    }


def test_main_upgrade_rollback_and_restored_reopen(main_tree, tmp_path, request):
    source = tmp_path / ".echobot"
    source.mkdir(mode=0o700)
    schema = run_step(main_tree, source, "seed")
    original = portable_files(source)
    assert run_step(ROOT, source, "fallback") == schema
    assert portable_files(source) == original
    assert run_step(ROOT, source, "upgrade") == schema
    upgraded = portable_files(source)
    assert upgraded != original
    assert run_step(main_tree, source, "rollback") == schema
    assert portable_files(source) == upgraded
    destination = tmp_path / "rehearsal"
    destination.mkdir(mode=0o700)
    started = perf_counter()
    result = rehearse(source, destination, source_stopped=True)
    elapsed_ms = (perf_counter() - started) * 1000
    inventory = verify(Path(result.backup))
    restored = Path(result.output)
    assert portable_files(restored) == portable_files(source) == upgraded
    assert run_step(ROOT, restored, "restored") == schema
    assert portable_files(restored) == upgraded
    metrics = {
        "backup_restore_ms": round(elapsed_ms, 3),
        "source_bytes": sum(entry["size"] for entry in inventory["files"].values()),
        "rehearsal_bytes": sum(p.stat().st_size for p in destination.rglob("*") if p.is_file()),
        "source_files": len(inventory["files"]),
    }
    request.node.user_properties.extend(metrics.items())
    print(metrics)
