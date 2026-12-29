"""Contracts for the self-hosted, source-only pipeline."""
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
CI = json.loads((ROOT / ".gitlab-ci.yml").read_text(encoding="utf-8"))


def test_feature_pushes_and_merge_requests_have_one_pipeline():
    rules = CI["workflow"]["rules"]
    assert rules[0] == {"if": '$CI_PIPELINE_SOURCE == "merge_request_event"'}
    skip, run = rules[1:3]
    assert skip["if"] == run["if"] + " && $CI_OPEN_MERGE_REQUESTS"
    assert skip["when"] == "never" and run.get("when") != "never"
    condition = '$CI_PIPELINE_SOURCE == "push" && $CI_COMMIT_BRANCH =~ /'
    assert run["if"].startswith(condition) and run["if"].endswith("/")
    pattern = re.compile(run["if"][len(condition):-1])
    for branch in ("feature/echobot-phase0-phase1", "migration/m4-wp26-20261103"):
        assert pattern.search(branch)
    for branch in ("docs/feature/test", "main", "featureless/x", "release/1"):
        assert not pattern.search(branch)
    assert "$CI_DEFAULT_BRANCH" in rules[3]["if"] and "CI_COMMIT_REF_PROTECTED" in rules[3]["if"]
    assert rules[-1] == {"when": "never"}


def test_browser_and_source_verification_are_required():
    job = CI["unit-tests"]
    assert job["variables"]["GIT_DEPTH"] == "0"
    script = "\n".join(job["script"])
    assert not job.get("allow_failure")
    assert "--require-hashes" in script
    assert "/bin/sh .ci/run-tests.sh" in script
    suites = (ROOT / ".ci/run-tests.sh").read_text()
    assert "tests/ci_browser.py" in suites
    assert "tests/rc_compatibility.py" in suites
    assert "-o 'python_files=test_*.py *_test.py rc_upgrade.py'" in suites
    assert 'PLAYWRIGHT_BROWSERS_PATH="$PLAYWRIGHT_BROWSERS_PATH"' in script
    assert suites.count("python -m pytest ") == 2
    reports = job["artifacts"]["reports"]["junit"]
    assert reports == ["ci-output/junit.xml", "ci-output/browser.xml"]
    assert all("--junitxml=" + name in suites for name in reports)
    version = re.search(r"(?m)^playwright==(\S+)", (ROOT / "requirements-dev.txt").read_text())
    assert f"playwright/python:v{version.group(1)}-" in CI["default"]["image"]
    assert "*.mjs" in "\n".join(CI["javascript-lint"]["script"])
    build = CI["source-build"]
    assert "unit-tests" in build["needs"] and not build.get("allow_failure")
    assert build["artifacts"]["when"] == "on_success"
    assert build["script"][-1] == "python .ci/m4-checks.py verify --output ci-output/source"


def test_ci_bootstrap_and_test_packages_are_hash_locked_and_isolated():
    steps = CI["unit-tests"]["script"]
    installs = [line for line in steps if " pip install " in line]
    assert len(installs) == 2
    bootstrap, packages = installs
    for line in installs:
        assert "--only-binary=:all:" in line and "--require-hashes" in line
    assert "--no-deps" in bootstrap and "--target /tmp/wp26-tools" in bootstrap
    assert bootstrap.endswith("-r .ci/uv-requirements.txt")
    lock = (ROOT / ".ci/uv-requirements.txt").read_text()
    lines = [part.strip().rstrip("\\").strip() for part in lock.splitlines()
             if part.strip() and not part.startswith("#")]
    assert re.fullmatch(r"uv==\d+\.\d+\.\d+", lines[0])
    assert len(lines) >= 3
    assert all(re.fullmatch(r"--hash=sha256:[a-f0-9]{64}", line) for line in lines[1:])
    assert packages.startswith("/tmp/wp26-tools/bin/uv pip install ")
    assert "--python /tmp/wp26-venv/bin/python" in packages
    assert packages.endswith("-r requirements-dev.txt")
    assert "python -m pip --python /tmp/wp26-venv/bin/python check" in steps
    assert "/tmp/wp26-tools" not in steps[-1]


@pytest.mark.parametrize(("unit", "browser"), [(0, 0), (1, 0), (0, 1), (2, 3)])
def test_suites_are_isolated_sequential_and_fail_closed(tmp_path, unit, browser):
    # WebKit needs a quiet rendering window. Both suites must still emit results.
    python = tmp_path / "python"
    python.write_text("""#!/bin/sh
set -eu
case "$*" in
    *tests/ci_browser.py*) suite=browser; status=$BROWSER_RESULT ;;
    *) suite=unit; status=$UNIT_RESULT ;;
esac
test -d "$HOME" && test -d "$TMPDIR" || exit 98
printf '%s\\n%s\\n' "$HOME" "$TMPDIR" > "$suite"
if [ "$suite" = "browser" ] && [ ! -f unit.done ]; then exit 99; fi
if [ "$suite" = "unit" ] && [ -f browser ]; then exit 98; fi
echo "$status" > "$suite.done"
exit "$status"
""")
    python.chmod(0o700)
    result = subprocess.run(
        ["/bin/sh", str(ROOT / ".ci/run-tests.sh")], cwd=tmp_path,
        env={"PATH": str(tmp_path) + os.pathsep + os.defpath, "TMPDIR": str(tmp_path),
             "UNIT_RESULT": str(unit), "BROWSER_RESULT": str(browser)},
        timeout=10, capture_output=True,
    )
    assert (result.returncode == 0) == (unit == browser == 0)
    paths = []
    for name, status in (("unit", unit), ("browser", browser)):
        assert int((tmp_path / (name + ".done")).read_text()) == status
        paths.extend((tmp_path / name).read_text().splitlines())
    assert len(set(paths)) == 4


def test_source_size_budget_covers_new_files_and_freezes_existing_exceptions(tmp_path):
    check = runpy.run_path(str(ROOT / ".ci/m4-checks.py"))["check_source_size"]
    old = "tests/test_web_static.py"
    paths = ["app.js", "web/content.json", old, "web/vendor/lib.js", "web/dist/chunk.js",
             "echobot/app/builtin_live2d/model/runtime/motion.motion3.json"]
    for name in paths:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = 1018 if name == old else 1000 if name in paths[:2] else 2000
        path.write_text("line\n" * lines)
    check(tmp_path, paths)
    for name in paths[:3]:
        path = tmp_path / name
        original = path.read_text()
        path.write_text(original + "extra")
        with pytest.raises(ValueError, match=name):
            check(tmp_path, paths)
        path.write_text(original)


def test_source_archive_normalizes_checkout_metadata(tmp_path):
    write_archive = runpy.run_path(str(ROOT / ".ci/m4-checks.py"))["write_source_archive"]
    work = tmp_path / "source"
    work.mkdir()
    names = ["app.py", "start.sh", "link"]
    for name in names[:2]:
        (work / name).write_text("fixture\n")
    (work / "link").symlink_to("app.py")
    epoch = 1700000000
    first, second = tmp_path / "a.tar.gz", tmp_path / "b.tar.gz"
    for archive, mask, timestamp in [(first, 0o022, epoch), (second, 0o000, epoch + 100)]:
        for name, mode in zip(names[:2], (0o666, 0o777), strict=True):
            (work / name).chmod(mode & ~mask)
            os.utime(work / name, (timestamp, timestamp))
        write_archive(work, archive, names, epoch)
    assert first.read_bytes() == second.read_bytes()
    with tarfile.open(first) as handle:
        assert handle.getmember("app.py").mode == 0o644
        assert handle.getmember("start.sh").mode == 0o755
        assert handle.getmember("link").issym()
        assert handle.getmember("link").linkname == "app.py"
        for member in handle:
            assert not member.mode & 0o022
            assert member.uid == member.gid == 0
            assert member.uname == member.gname == ""
            assert member.mtime == epoch


@pytest.mark.parametrize("failure", ["hash", "contents", "missing", "duplicate", "outside", "head", "writable", "ok"])
def test_source_verifier_checks_contents_and_identity(tmp_path, failure):
    import hashlib
    work = tmp_path / "example"
    work.mkdir()
    (work / "app.py").write_text("print(1)\n")
    (work / "app.py").chmod(0o666 if failure == "writable" else 0o644)
    (work / "link").symlink_to("../other" if failure == "outside" else "app.py")
    names = ["app.py", "link"]
    archive = tmp_path / "example-source.tar.gz"
    with tarfile.open(archive, "w:gz", dereference=False) as output:
        for name in names:
            if name != "link" or failure != "missing":
                output.add(work / name, arcname=name)
        if failure == "duplicate":
            output.add(work / "app.py", arcname="app.py")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = {
        "artifact": archive.name, "project": work.name, "head": "bad" if failure == "head" else "abc",
        "kind": "source-bundle", "container_image_built": False, "files": len(names),
        "uncommitted_changes": False, "sha256": "bad" if failure == "hash" else digest,
    }
    (tmp_path / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False))
    if failure == "contents":
        (work / "app.py").write_text("print(2)\n")
    verify = runpy.run_path(str(ROOT / ".ci/m4-checks.py"))["verify_bundle"]
    if failure == "ok":
        verify(work, tmp_path, names, "abc")
    else:
        with pytest.raises(ValueError):
            verify(work, tmp_path, names, "abc")
