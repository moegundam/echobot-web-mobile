"""Keep raw scans and require complete release evidence for verified backports."""
import argparse
import json
from pathlib import Path
import runpy
import subprocess
import sys

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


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


def locked_inventory():
    locked = set()
    verify_python = runpy.run_path(".ci/runtime-checks.py")["verify_python"]
    for pin in verify_python(Path("requirements.txt").read_text()):
        requirement = Requirement(pin)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        specifier, = requirement.specifier
        locked.add((canonicalize_name(requirement.name), specifier.version))
    return locked


def validate_release(report, status, locked, verified, cdx, cdx_status):
    pending = evaluate(report, status, verified_backports=verified)
    if pending:
        raise ValueError(f"Unresolved release findings: {pending}")
    if cdx_status != status or cdx.get("bomFormat") != "CycloneDX":
        raise ValueError("Inconsistent CycloneDX audit")
    packages = report["dependencies"]
    components = cdx["components"]
    refs = {c["bom-ref"]: (canonicalize_name(c["name"]), c["version"]) for c in components}
    observed = {(canonicalize_name(p["name"]), p["version"]) for p in packages}
    if (observed != locked or set(refs.values()) != locked
            or len(locked) != len(packages) or len(locked) != len(components)):
        raise ValueError("Incomplete or inconsistent release inventory")
    findings = [(canonicalize_name(p["name"]), p["version"], v["id"])
                for p in packages for v in p["vulns"]]
    sbom_findings = []
    for finding in cdx.get("vulnerabilities", []):
        if not finding.get("affects"):
            raise ValueError("Unattributed SBOM finding")
        for target in finding["affects"]:
            sbom_findings.append((*refs[target["ref"]], finding["id"]))
    if sorted(findings) != sorted(sbom_findings):
        raise ValueError("Release scans disagree on affected packages")


def main(output, release=None, cdx_status=None):
    output.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([
        sys.executable, "-m", "pip_audit", "--requirement", "requirements.txt",
        "--strict", "--disable-pip", "--require-hashes", "--format", "json",
        "--progress-spinner", "off", "--output", str(output),
    ], timeout=180, check=False)
    report = json.loads(output.read_text())
    verified = verify_pillow_backport(report)
    if release is not None:
        validate_release(report, result.returncode, locked_inventory(), verified,
                         json.loads(release.read_text()), cdx_status)
    pending = evaluate(report, result.returncode, verified_backports=verified)
    if pending:
        print("Release pending upstream fixes. Retain full scan and recheck before publishing:", *pending)
    else:
        if verified:
            print("Verified source backport retained full dependency audit:", *sorted(item[2] for item in verified))
        else:
            print("No reported runtime dependency findings")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--release", type=Path, metavar="CYCLONEDX_JSON")
    parser.add_argument("--cdx-status", type=int)
    args = parser.parse_args()
    main(args.output, args.release, args.cdx_status)
