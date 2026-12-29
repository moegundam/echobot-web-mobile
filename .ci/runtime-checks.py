"""Hash the deployment inputs and actually prepare all three runtime asset sets.

This job needs only Python. Docker builds and container tests run separately on
an isolated rootless engine and must reproduce this exact input manifest.
"""
import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil
import sys
import tempfile


FILES = (
    "Dockerfile", ".dockerignore", "requirements.txt", "compose.yaml", "compose.production.yaml",
    ".ci/package.json", ".ci/package-lock.json", ".ci/runtime-assets.py", ".ci/web-bundle.mjs",
    ".ci/pillow_backport.py", "security/pillow-backport.json",
    "README.md", "README_EN.md", "LICENSE", "NOTICE.md",
)
TREES = ("echobot", "assets", "skills", "deploy/nginx")
NGINX = r"cgr\.dev/chainguard/nginx@sha256:[a-f0-9]{64}"


def verify_python(lock):
    packages = {}
    for line in lock.replace("\\\n", " ").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        requirement, *digests = line.split("--hash=")
        pin = requirement.partition(";")[0].strip()
        if not re.fullmatch(r"[\w.-]+==[\w.+-]+", pin):
            raise ValueError("A Python requirement is not pinned")
        if not digests or any(not re.fullmatch(r"sha256:[a-f0-9]{64}", d.strip()) for d in digests):
            raise ValueError(f"Invalid wheel hashes for {pin}")
        packages[requirement.strip()] = sorted(d.strip() for d in digests)
    if not packages:
        raise ValueError("Empty Python lock")
    return packages


def verify_node(lock):
    entries = []
    for name, package in lock["packages"].items():
        if not name:
            continue
        if not package.get("resolved", "").startswith("https://registry.npmjs.org/"):
            raise ValueError(f"Unexpected npm registry for {name}")
        if not re.fullmatch(r"sha512-[A-Za-z0-9+/]{86}==", package.get("integrity", "")):
            raise ValueError(f"Invalid npm integrity for {name}")
        entries.append(name)
    if not entries:
        raise ValueError("Empty npm lock")
    return len(entries)


def inventory(root):
    digest = hashlib.sha256()
    size = 0
    count = 0
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Unexpected symlink in image inputs")
        if path.is_file():
            data = path.read_bytes()
            count += 1
            size += len(data)
            digest.update(path.relative_to(root).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(data).digest())
    return {"sha256": digest.hexdigest(), "files": count, "bytes": size}


def runtime_inputs(root, work):
    runtime = verify_python((root / "requirements.txt").read_text())
    dev = verify_python((root / "requirements-dev.txt").read_text())
    if any(dev.get(name) != hashes for name, hashes in runtime.items()):
        raise ValueError("The runtime pins and hashes must be exercised by the test environment")
    verify_python((root / ".ci/uv-requirements.txt").read_text())
    node = verify_node(json.loads((root / ".ci/package-lock.json").read_text()))
    ingress, = re.findall(NGINX, (root / "compose.yaml").read_text())
    for path in ("compose.production.yaml", ".github/workflows/ci.yml"):
        if re.findall(NGINX, (root / path).read_text()) != [ingress]:
            raise ValueError(f"Inconsistent ingress digest in {path}")
    dockerfile = (root / "Dockerfile").read_text()
    images = re.findall(r"^FROM (\S+)", dockerfile, flags=re.M)
    if not images or any(not re.fullmatch(r"\S+@sha256:[a-f0-9]{64}", i) for i in images if i != "python-base"):
        raise ValueError("An external image is not pinned")
    source = work / "inputs"
    for item in FILES:
        target = source / item
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / item, target)
    for tree in TREES:
        shutil.copytree(root / tree, source / tree, symlinks=True,
                        ignore=shutil.ignore_patterns("dist", "__pycache__", "*.pyc", ".DS_Store"))
    digest = inventory(source)
    prepare = runpy.run_path(str(source / ".ci/runtime-assets.py"))["prepare_runtime_assets"]
    variants = {}
    for variant in ("standard", "full", "light"):
        destination = work / variant
        prepare(source, destination, variant=variant)
        for tree in ("builtin_live2d", "builtin_stage_backgrounds"):
            files = (destination / "echobot/app" / tree).rglob("*")
            if any(p.is_file() for p in files) != (variant != "light"):
                raise ValueError(f"{tree} did not match {variant}")
        variants[variant] = inventory(destination)
    return {"input_sha256": digest["sha256"], "ingress": ingress, "variants": variants,
            "python_pins": len(runtime), "node_pins": node, "container_image_built": False}


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        result = runtime_inputs(Path(__file__).resolve().parents[1], Path(work))
    path = Path(sys.argv[1])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    print("Runtime inputs verified", result["input_sha256"])
