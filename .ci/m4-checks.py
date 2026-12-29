"""M4 與 CI 共用的語法檢查與可追溯 source artifact 建置。"""
from __future__ import annotations
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tarfile

ROOT = Path(__file__).resolve().parents[1]

# Existing oversize files have a fixed ceiling. No directory-wide exemptions for tests.
LEGACY_LINES = {
    "echobot/skills/skill-creator/eval-viewer/viewer.html": 1325,
    "tests/app_api_fixtures.py": 1287,
    "tests/test_agent.py": 1586,
    "tests/test_api_chat.py": 1362,
    "tests/test_api_models.py": 1463,
    "tests/test_api_sessions.py": 1024,
    "tests/test_api_transactions.py": 1087,
    "tests/test_approval_resume_hardening.py": 1248,
    "tests/test_character_deletions.py": 1102,
    "tests/test_coordinator.py": 1362,
    "tests/test_gateway.py": 2878,
    "tests/test_memory_v2_runtime.py": 1117,
    "tests/test_web_static.py": 1018,
}
SOURCE_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx", ".html", ".css",
    ".json", ".sh", ".yml", ".yaml", ".toml", ".vue", ".scss", ".sql",
}


def check_source_size(root: Path, files: list[str]) -> None:
    violations = []
    for name in files:
        path = Path(name)
        if path.suffix not in SOURCE_EXTENSIONS or name.endswith((".min.js", ".min.css", "package-lock.json")):
            continue
        if {"vendor", "dist", "node_modules"}.intersection(path.parts):
            continue
        if name.startswith("echobot/app/builtin_live2d/") and path.suffix == ".json":
            continue
        limit = LEGACY_LINES.get(name, 1000)
        count = len((root / path).read_bytes().splitlines())
        if count > limit:
            violations.append(f"{name} ({count} > {limit})")
    if violations:
        raise ValueError("請拆分超過行數上限的原始碼檔案 " + ", ".join(violations))


def candidates() -> list[str]:
    raw = subprocess.check_output(["git", "ls-files", "-co", "--exclude-standard", "-z"], cwd=ROOT)
    return sorted(set(p.decode() for p in raw.split(b"\0") if p))


def check_source_paths(root: Path, files: list[str]) -> None:
    for name in files:
        path = root / name
        for part in Path(name).parts:
            if (part in {".git", "..", "auth.json", "90-private", ".echobot", "ci-output"}
                    or (part.startswith(".env") and not part.endswith(".example"))
                    or part.endswith((".key", ".pem"))):
                raise ValueError("執行資料、憑證及建置產物不可進入原始碼封裝")
        if (Path(name).is_absolute() or not path.is_file()
                or not path.resolve().is_relative_to(root)
                or (path.is_symlink() and path.readlink().is_absolute())):
            raise ValueError("原始碼路徑或連結無效")


def _source_mode(mode: int) -> int:
    # Git tracks whether a regular file is executable, not the checkout's umask.
    return 0o755 if mode & 0o100 else 0o644


def write_source_archive(root: Path, archive: Path, files: list[str], epoch: int) -> None:
    def normalize(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.mode = 0o755 if member.issym() else _source_mode(member.mode)
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        member.mtime = epoch
        return member

    with (
        archive.open("wb") as raw,
        gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=epoch, compresslevel=6) as stream,
        tarfile.open(fileobj=stream, mode="w", dereference=False) as handle,
    ):
        for filename in sorted(files):
            handle.add(root / filename, arcname=filename, recursive=False, filter=normalize)


def verify_bundle(root: Path, output: Path, files: list[str], head: str) -> None:
    """Verify the archive directly against the checkout without extracting it."""
    check_source_paths(root, files)
    archive = output / (root.name + "-source.tar.gz")
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    with archive.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    expected = {
        "project": root.name, "head": head, "files": len(files), "sha256": digest,
        "artifact": archive.name, "kind": "source-bundle", "container_image_built": False,
    }
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise ValueError("封裝清單、版本或 SHA-256 不符")
    remaining = set(files)
    with tarfile.open(archive, "r:gz") as handle:
        for member in handle:
            if member.name not in remaining:
                raise ValueError("封裝出現額外或重複項目")
            remaining.remove(member.name)
            path = root / member.name
            if path.is_symlink():
                if not member.issym() or member.linkname != os.readlink(path):
                    raise ValueError("封裝連結與來源不符")
            elif (not member.isfile() or member.size != path.stat().st_size
                  or member.mode != _source_mode(path.stat().st_mode)
                  or handle.extractfile(member).read() != path.read_bytes()):
                raise ValueError("封裝內容與來源不符")
    if remaining:
        raise ValueError("封裝缺少檔案")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["lint", "javascript", "build", "verify"])
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    files = candidates()
    if args.action == "lint":
        check_source_size(ROOT, files)
        python_files = [p for p in files if p.endswith(".py")]
        assert python_files, "缺少 Python source"
        for filename in python_files:
            compile((ROOT / filename).read_bytes(), filename, "exec")
        subprocess.run(["git", "diff", "--check"], cwd=ROOT, check=True)
        print(json.dumps({"python_files": len(python_files), "syntax": "pass", "whitespace": "pass"}, ensure_ascii=False))
    elif args.action == "javascript":
        js_files = [p for p in files if p.endswith((".js", ".mjs")) and not p.endswith(".min.js") and "vendor" not in Path(p).parts]
        assert js_files, "缺少 JavaScript source"
        for filename in js_files:
            subprocess.run(["node", "--check", str(ROOT / filename)], check=True, capture_output=True)
        print(json.dumps({"javascript_files": len(js_files), "syntax": "pass"}, ensure_ascii=False))
    else:
        if args.output is None:
            parser.error("build / verify 必須指定 --output")
        output = args.output.resolve()
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        if args.action == "verify":
            verify_bundle(ROOT, output, files, head)
            print(json.dumps({"verified": True, "files": len(files), "head": head}, ensure_ascii=False))
            return
        check_source_paths(ROOT, files)
        output.mkdir(parents=True, exist_ok=True)
        archive = output / (ROOT.name + "-source.tar.gz")
        epoch = int(subprocess.check_output(["git", "show", "-s", "--format=%ct", head], cwd=ROOT))
        write_source_archive(ROOT, archive, files, epoch)
        with archive.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        manifest = {
            "project": ROOT.name, "head": head,
            "uncommitted_changes": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)),
            "files": len(files), "sha256": digest, "artifact": archive.name,
            "kind": "source-bundle", "container_image_built": False,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(manifest, ensure_ascii=False))


if __name__ == "__main__":
    main()
