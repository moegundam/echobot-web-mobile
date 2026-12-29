"""Build and verify the exact upstream Pillow security backport.

The distribution remains the upstream 13.0.0 release.  This script replaces only
``PIL._imagingmath`` with a source- and patch-verified build, keeping the
released wheel's codecs and Python modules intact.  It is deliberately narrow:
the operation fails as soon as the locked Pillow version or source changes.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import importlib.metadata
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
RECORD = ROOT / "security" / "pillow-backport.json"
OLD_MACROS = b"""#define DIV_I(type, v1, v2) ((v2) != 0) ? (v1) / (v2) : 0
#define DIV_F(type, v1, v2) ((v2) != 0.0F) ? (v1) / (v2) : 0.0F

#define MOD_I(type, v1, v2) ((v2) != 0) ? (v1) % (v2) : 0
#define MOD_F(type, v1, v2) ((v2) != 0.0F) ? fmod((v1), (v2)) : 0.0F
"""
NEW_MACROS = b"""/* Handle potential overflow of INT32_MIN / -1 */
#define DIV_I(type, v1, v2) \\
    ((v2) == 0) ? 0 : ((v2) == -1 && (v1) == INT32_MIN) ? INT32_MIN : (v1) / (v2)
#define DIV_F(type, v1, v2) ((v2) == 0.0F) ? 0.0F : (v1) / (v2)

#define MOD_I(type, v1, v2) ((v2) == 0 || (v2) == -1) ? 0 : (v1) % (v2)
#define MOD_F(type, v1, v2) ((v2) == 0.0F) ? 0.0F : fmod((v1), (v2))
"""


def _record() -> dict[str, str]:
    record = json.loads(RECORD.read_text(encoding="utf-8"))
    expected = {
        "schema_version": 1,
        "package": "Pillow",
        "version": "13.0.0",
        "advisory": "CVE-2026-137940",
    }
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError("Pillow backport record is invalid")
    for key, length in (("upstream_commit", 40), ("upstream_patch_sha256", 64),
                        ("source_sha256", 64), ("imagingmath_source_sha256", 64),
                        ("patched_source_sha256", 64)):
        value = record.get(key)
        if not isinstance(value, str) or len(value) != length or any(char not in "0123456789abcdef" for char in value):
            raise ValueError(f"Pillow backport record has invalid {key}")
    return record


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _safe_extract(archive: Path, destination: Path) -> Path:
    with tarfile.open(archive, "r:gz") as source:
        members = source.getmembers()
        if not members or any(member.issym() or member.islnk() or Path(member.name).is_absolute()
                              or ".." in Path(member.name).parts for member in members):
            raise ValueError("Pillow source archive contains an unsafe member")
        roots = {Path(member.name).parts[0] for member in members if member.name}
        if roots != {"pillow-13.0.0"}:
            raise ValueError("Unexpected Pillow source archive layout")
        source.extractall(destination, filter="data")
    return destination / "pillow-13.0.0"


def _patched_source(source: Path) -> Path:
    target = source / "src" / "_imagingmath.c"
    content = target.read_bytes()
    if content.count(OLD_MACROS) != 1:
        raise ValueError("Unexpected upstream Pillow ImageMath source")
    target.write_bytes(content.replace(OLD_MACROS, NEW_MACROS))
    return target


def _pillow_package() -> Path:
    version = importlib.metadata.version("Pillow")
    if version != "13.0.0":
        raise ValueError(f"Backport requires Pillow 13.0.0, found {version}")
    import PIL
    package = Path(PIL.__file__).resolve().parent
    if sys.prefix == sys.base_prefix or package != Path(sysconfig.get_path("platlib")).resolve() / "PIL":
        raise ValueError("A dedicated virtual environment with its own Pillow is required")
    if package.name != "PIL":
        raise ValueError("Unexpected Pillow installation path")
    return package


def _extension_target(package: Path) -> Path:
    suffix = sysconfig.get_config_var("EXT_SUFFIX")
    if not isinstance(suffix, str) or not suffix:
        raise ValueError("Python extension suffix is unavailable")
    target = package / ("_imagingmath" + suffix)
    if target.is_symlink() or not target.is_file():
        raise ValueError("Installed Pillow is missing _imagingmath")
    return target


def _wheel_record_path(package: Path) -> Path:
    candidates = [
        path for path in package.parent.glob("*-13.0.0.dist-info/RECORD")
        if path.parent.name.casefold() == "pillow-13.0.0.dist-info"
    ]
    if len(candidates) != 1:
        raise ValueError("Installed Pillow wheel RECORD is unavailable")
    return candidates[0]


def _record_entry(path: Path) -> tuple[str, str]:
    digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).rstrip(b"=").decode()
    return "sha256=" + digest, str(path.stat().st_size)


def _update_wheel_record(package: Path, target: Path, metadata_path: Path) -> Path:
    record_path = _wheel_record_path(package)
    root = package.parent
    expected = {
        target.relative_to(root).as_posix(): _record_entry(target),
        metadata_path.relative_to(root).as_posix(): _record_entry(metadata_path),
    }
    rows = list(csv.reader(record_path.read_text(encoding="utf-8").splitlines()))
    seen = set()
    for row in rows:
        if row and row[0] in expected:
            row[1:3] = expected[row[0]]
            seen.add(row[0])
    for relative, entry in expected.items():
        if relative not in seen:
            rows.append([relative, *entry])
    output = io.StringIO(newline="")
    csv.writer(output, lineterminator="\n").writerows(rows)
    record_path.write_text(output.getvalue(), encoding="utf-8")
    return record_path


def _verify_wheel_record(package: Path, target: Path, metadata_path: Path) -> None:
    root = package.parent
    expected = {
        target.relative_to(root).as_posix(): _record_entry(target),
        metadata_path.relative_to(root).as_posix(): _record_entry(metadata_path),
    }
    rows = {row[0]: tuple(row[1:3]) for row in csv.reader(_wheel_record_path(package).read_text(encoding="utf-8").splitlines()) if row}
    if any(rows.get(relative) != entry for relative, entry in expected.items()):
        raise ValueError("Pillow wheel RECORD does not match the verified backport")


def _compile(source_file: Path, target: Path) -> Path:
    compiler = os.environ.get("CC", "cc")
    if shutil.which(compiler) is None:
        raise ValueError(f"C compiler is unavailable: {compiler}")
    include = sysconfig.get_config_var("INCLUDEPY")
    if not isinstance(include, str) or not include or not (Path(include) / "Python.h").is_file():
        raise ValueError("Python headers are unavailable")
    output = target.with_name(target.name + ".echobot-new")
    if output.is_symlink():
        raise ValueError("Unexpected compiler output symlink")
    if output.exists():
        if not output.is_file():
            raise ValueError("Unexpected Pillow backport compiler output path")
        output.unlink()
    command = [compiler, "-O3", "-fPIC", "-shared", "-I" + include,
               "-I" + str(source_file.parent), str(source_file), "-o", str(output), "-lm"]
    if platform.system() == "Darwin":
        command.extend(["-undefined", "dynamic_lookup"])
    subprocess.run(command, check=True, timeout=120)
    if not output.is_file():
        raise ValueError("Pillow backport compiler did not produce an extension")
    return output


def _verify_behavior(target: Path) -> None:
    from PIL import Image, ImageMath
    from PIL import _imagingmath
    if Path(_imagingmath.__file__).resolve() != target.resolve():
        raise ValueError("Pillow imported an unexpected ImageMath extension")
    numerator = Image.new("I", (1, 1), -(2**31))
    denominator = Image.new("I", (1, 1), -1)
    division = ImageMath.lambda_eval(lambda args: args["a"] / args["b"], a=numerator, b=denominator)
    modulo = ImageMath.lambda_eval(lambda args: args["a"] % args["b"], a=numerator, b=denominator)
    if division.getpixel((0, 0)) != -(2**31) or modulo.getpixel((0, 0)) != 0:
        raise ValueError("Pillow ImageMath backport behavior was not verified")


def apply() -> None:
    record = _record()
    package = _pillow_package()
    target = _extension_target(package)
    metadata_path = package / "_echobot_pillow_backport.json"
    record_path = _wheel_record_path(package)
    if metadata_path.is_symlink() or record_path.is_symlink() or record_path.parent.is_symlink():
        raise ValueError("Unexpected symlink in Pillow metadata")
    previous_binary = target.read_bytes()
    previous_metadata = metadata_path.read_bytes() if metadata_path.exists() else None
    previous_record = record_path.read_bytes()
    with tempfile.TemporaryDirectory(prefix="echobot-pillow-") as temporary:
        root = Path(temporary)
        archive = root / "pillow-13.0.0.tar.gz"
        supplied_archive = os.environ.get("ECHOBOT_PILLOW_SOURCE_ARCHIVE", "").strip()
        if supplied_archive:
            shutil.copyfile(supplied_archive, archive)
        else:
            with urlopen(record["source_url"], timeout=60) as response, archive.open("wb") as output:
                shutil.copyfileobj(response, output)
        if _sha256(archive) != record["source_sha256"]:
            raise ValueError("Pillow source SHA-256 mismatch")
        source = _safe_extract(archive, root)
        source_file = source / "src" / "_imagingmath.c"
        if _sha256(source_file) != record["imagingmath_source_sha256"]:
            raise ValueError("Pillow ImageMath source SHA-256 mismatch")
        source_file = _patched_source(source)
        if _sha256(source_file) != record["patched_source_sha256"]:
            raise ValueError("Patched Pillow ImageMath source SHA-256 mismatch")
        output = _compile(source_file, target)
        try:
            os.replace(output, target)
            metadata = {**record, "extension_sha256": _sha256(target)}
            metadata_path.write_text(json.dumps(metadata, sort_keys=True) + "\n", encoding="utf-8")
            _update_wheel_record(package, target, metadata_path)
            # A fresh interpreter prevents a previously imported native module from
            # satisfying the regression test from its in-memory extension cache.
            subprocess.run([sys.executable, str(Path(__file__)), "verify"], check=True, timeout=30)
        except BaseException:
            target.write_bytes(previous_binary)
            if previous_metadata is None:
                metadata_path.unlink(missing_ok=True)
            else:
                metadata_path.write_bytes(previous_metadata)
            record_path.write_bytes(previous_record)
            raise


def verify() -> None:
    record = _record()
    package = _pillow_package()
    installed = json.loads((package / "_echobot_pillow_backport.json").read_text(encoding="utf-8"))
    target = _extension_target(package)
    if ({key: installed.get(key) for key in record} != record
            or installed.get("extension_sha256") != _sha256(target)):
        raise ValueError("Installed Pillow backport provenance does not match source record")
    _verify_wheel_record(package, target, package / "_echobot_pillow_backport.json")
    _verify_behavior(target)
    print(json.dumps(installed, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("apply", "verify"))
    action = parser.parse_args().action
    {"apply": apply, "verify": verify}[action]()
