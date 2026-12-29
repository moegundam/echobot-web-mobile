"""Release input checks are identical in CI and in a clean rootless build context."""
import json
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / ".ci" / "runtime-checks.py"


def test_runtime_artifacts_required_by_source_build():
    ci = json.loads((ROOT / ".gitlab-ci.yml").read_text())
    job = ci["runtime-verification"]
    assert not job.get("allow_failure")
    assert "runtime-verification" in ci["source-build"]["needs"]
    assert "ci-output/runtime-inputs.json" in job["artifacts"]["paths"]
    assert any("runtime-checks.py" in line for line in job["script"])
    assert any("npm audit" in line for line in ci["javascript-lint"]["script"])
    assert any("validate_vulnerability_exceptions" in line for line in ci["unit-tests"]["script"])
    assert "docker.sock" not in json.dumps(ci)
    assert "privileged" not in json.dumps(ci)
    assert any("audit-runtime.py" in line for line in ci["unit-tests"]["script"])
    assert any("pillow_backport.py apply" in line for line in ci["unit-tests"]["script"])
    assert any("pillow_backport.py verify" in line for line in ci["unit-tests"]["script"])
    assert "ci-output/dependency-audit.json" in ci["unit-tests"]["artifacts"]["paths"]


def test_audit_distinguishes_pending_upstream_from_broken_or_actionable_results():
    gate = runpy.run_path(str(ROOT / ".ci/audit-runtime.py"))
    dependency = {"name": "example", "version": "1.0", "vulns": []}
    assert gate["evaluate"]({"dependencies": [dependency]}, 0) == []
    dependency["vulns"] = [{"id": "example-advisory", "fix_versions": []}]
    assert gate["evaluate"]({"dependencies": [dependency]}, 1) == ["example-advisory"]
    for invalid in ({}, {"dependencies": []}, {"dependencies": [{"skip_reason": "offline"}]}):
        with pytest.raises(ValueError):
            gate["evaluate"](invalid, 1)
    dependency["vulns"][0]["fix_versions"] = ["1.1"]
    with pytest.raises(ValueError):
        gate["evaluate"]({"dependencies": [dependency]}, 1)


def test_audit_requires_a_verified_identity_for_the_pillow_backport():
    gate = runpy.run_path(str(ROOT / ".ci/audit-runtime.py"))
    report = {"dependencies": [{
        "name": "pillow", "version": "13.0.0",
        "vulns": [{"id": "CVE-2026-137940", "fix_versions": []}],
    }]}
    assert gate["evaluate"](report, 1) == ["CVE-2026-137940"]
    verified = {("pillow", "13.0.0", "CVE-2026-137940")}
    assert gate["evaluate"](report, 1, verified_backports=verified) == []


def test_pinned_packages_are_exact_and_require_an_integrity_hash():
    gate = runpy.run_path(str(GATE))
    package = {"version": "1.1.0", "resolved": "https://registry.npmjs.org/example/-/example-1.1.0.tgz"}
    for digest in ("", "sha512-a", "sha1-" + "A" * 86 + "=="):
        with pytest.raises(ValueError):
            gate["verify_node"]({"packages": {"node_modules/example": dict(package, integrity=digest)}})
    for lock in ("name>=1\n", "name==1\n", "name==1 --hash=sha256:11\n", "-e local\n"):
        with pytest.raises(ValueError):
            gate["verify_python"](lock)


def test_prepared_variants_match_runtime_contract(tmp_path):
    gate = runpy.run_path(str(GATE))
    result = gate["runtime_inputs"](ROOT, tmp_path)
    assert result["variants"]["light"]["bytes"] < result["variants"]["standard"]["bytes"]
    assert result["variants"]["standard"]["bytes"] < result["variants"]["full"]["bytes"]
    assert len({entry["sha256"] for entry in result["variants"].values()}) == 3
    assert len(result["input_sha256"]) == 64
    assert result["ingress"].startswith("cgr.dev/chainguard/nginx@sha256:")
