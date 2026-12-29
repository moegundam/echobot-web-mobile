"""Development dependency review. The separate publish gate remains strict."""
import json
from pathlib import Path
import subprocess
import sys


PATCHED_BACKPORTS = {
    ("pillow", "13.0.0", "CVE-2026-137940"),
}


def evaluate(report, status, *, verified_backports=()):
    packages = report.get("dependencies")
    if not packages or status not in (0, 1):
        raise ValueError("Incomplete dependency audit")
    pending = []
    observed = []
    updates = []
    for package in packages:
        if package.get("skip_reason") or not package.get("version") or "vulns" not in package:
            raise ValueError("A dependency was not audited")
        for finding in package["vulns"]:
            advisory = finding["id"]
            observed.append(advisory)
            if finding["fix_versions"]:
                updates.append(package["name"])
            else:
                identity = (str(package["name"]).casefold(), str(package["version"]), advisory)
                if identity not in verified_backports:
                    pending.append(advisory)
    if updates:
        raise ValueError("Update affected runtime pins: " + ", ".join(sorted(set(updates))))
    if bool(observed) != bool(status):
        raise ValueError("Inconsistent dependency audit result")
    return pending


def verify_pillow_backport(report):
    observed = {
        (str(package.get("name")).casefold(), str(package.get("version")), finding.get("id"))
        for package in report.get("dependencies", [])
        if isinstance(package, dict)
        for finding in package.get("vulns", [])
        if isinstance(finding, dict)
    }
    required = PATCHED_BACKPORTS.intersection(observed)
    if required:
        subprocess.run([sys.executable, ".ci/pillow_backport.py", "verify"], check=True, timeout=30)
    return required


def main(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([
        sys.executable, "-m", "pip_audit", "--requirement", "requirements.txt",
        "--strict", "--disable-pip", "--require-hashes", "--format", "json",
        "--progress-spinner", "off", "--output", str(output),
    ], timeout=180, check=False)
    report = json.loads(output.read_text())
    verified = verify_pillow_backport(report)
    pending = evaluate(report, result.returncode, verified_backports=verified)
    if pending:
        print("Release pending upstream fixes. Retain full scan and recheck before publishing:", *pending)
    else:
        if verified:
            print("Verified source backport retained full dependency audit:", *sorted(item[2] for item in verified))
        else:
            print("No reported runtime dependency findings")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
