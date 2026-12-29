#!/usr/bin/env python3
"""Prepare the application resources copied into a Docker runtime image.

The source tree is never modified.  This makes the smaller image variants safe
for normal builds while retaining a ``full`` variant for users who need every
documentation image and bundled visual asset.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from typing import Final


FULL: Final = "full"
STANDARD: Final = "standard"
LIGHT: Final = "light"
VARIANTS: Final = frozenset((FULL, STANDARD, LIGHT))
_MATHJAX_REQUIRED: Final = (
    Path("app/web/vendor/mathjax/LICENSE"),
    Path("app/web/vendor/mathjax/tex-svg.js"),
)
_OPTIONAL_VISUAL_TREES: Final = (
    Path("app/builtin_live2d"),
    Path("app/builtin_stage_backgrounds"),
)


def _tree_size(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _copy_tree(source: Path, destination: Path) -> None:
    shutil.copytree(source, destination, symlinks=True, copy_function=shutil.copy2)


def _require_mathjax_runtime(echobot_root: Path) -> None:
    missing = [str(path) for path in _MATHJAX_REQUIRED if not (echobot_root / path).is_file()]
    if missing:
        raise FileNotFoundError(
            "The runtime variant would omit required MathJax files: " + ", ".join(missing),
        )


def prepare_runtime_assets(
    source_root: Path,
    output_root: Path,
    *,
    variant: str = STANDARD,
) -> dict[str, int | str]:
    """Copy a safe, image-specific subset of resources into an empty directory.

    ``standard`` is the default and preserves every application-visible asset.
    It removes only root ``assets/`` documentation screenshots after their
    application references were checked. ``light`` also leaves the optional
    built-in Live2D and stage-background directories empty; user-uploaded
    equivalents stay in the persistent workspace volume and continue to work.
    """

    if variant not in VARIANTS:
        raise ValueError(f"Unsupported runtime asset variant: {variant}")

    source_root = source_root.resolve()
    output_root = output_root.resolve()
    if output_root.exists():
        raise FileExistsError(f"Runtime asset output already exists: {output_root}")
    if source_root == output_root or source_root in output_root.parents:
        raise ValueError("Runtime asset output must not be inside the source tree")

    source_echobot = source_root / "echobot"
    source_assets = source_root / "assets"
    if not source_echobot.is_dir() or not source_assets.is_dir():
        raise FileNotFoundError("Expected echobot/ and assets/ under the source root")
    _require_mathjax_runtime(source_echobot)

    output_root.mkdir(parents=True)
    output_echobot = output_root / "echobot"
    output_assets = output_root / "assets"
    _copy_tree(source_echobot, output_echobot)

    if variant == FULL:
        _copy_tree(source_assets, output_assets)
    else:
        # Keep the path for backwards-compatible bind mounts, but documentation
        # screenshots do not need to enter a normal application runtime image.
        output_assets.mkdir()

    if variant == LIGHT:
        for relative_path in _OPTIONAL_VISUAL_TREES:
            target = output_echobot / relative_path
            if target.exists():
                shutil.rmtree(target)
            target.mkdir(parents=True)

    _require_mathjax_runtime(output_echobot)
    return {
        "variant": variant,
        "source_bytes": _tree_size(source_echobot) + _tree_size(source_assets),
        "output_bytes": _tree_size(output_root),
    }


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--variant", choices=sorted(VARIANTS), default=STANDARD)
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    summary = prepare_runtime_assets(args.source, args.output, variant=args.variant)
    print(
        "prepared runtime assets: "
        f"variant={summary['variant']} "
        f"source_bytes={summary['source_bytes']} "
        f"output_bytes={summary['output_bytes']}",
    )


if __name__ == "__main__":
    main()
