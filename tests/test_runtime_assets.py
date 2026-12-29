from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".ci" / "runtime-assets.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("runtime_assets", MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_source_tree(root: Path) -> None:
    (root / "echobot" / "app" / "builtin_live2d").mkdir(parents=True)
    (root / "echobot" / "app" / "builtin_stage_backgrounds").mkdir(parents=True)
    mathjax = root / "echobot" / "app" / "web" / "vendor" / "mathjax"
    mathjax.mkdir(parents=True)
    (mathjax / "LICENSE").write_text("MathJax license", encoding="utf-8")
    (mathjax / "tex-svg.js").write_text("MathJax runtime", encoding="utf-8")
    (mathjax / "input" / "tex.js").parent.mkdir(parents=True)
    (mathjax / "input" / "tex.js").write_text("optional module", encoding="utf-8")
    (root / "echobot" / "app" / "builtin_live2d" / "model.model3.json").write_text(
        "{}",
        encoding="utf-8",
    )
    (root / "echobot" / "app" / "builtin_stage_backgrounds" / "stage.png").write_bytes(
        b"stage",
    )
    (root / "assets").mkdir()
    (root / "assets" / "webui_screenshot.png").write_bytes(b"docs-only")


@pytest.mark.parametrize("variant", ("full", "standard", "light"))
def test_runtime_asset_variants_preserve_required_mathjax_and_source(
    tmp_path: Path,
    variant: str,
) -> None:
    module = _load_module()
    source = tmp_path / "source"
    _write_source_tree(source)
    source_snapshot = {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file()
    }

    output = tmp_path / "output"
    summary = module.prepare_runtime_assets(source, output, variant=variant)

    assert summary["variant"] == variant
    assert (output / "echobot" / "app" / "web" / "vendor" / "mathjax" / "LICENSE").read_text(
        encoding="utf-8"
    ) == "MathJax license"
    assert (output / "echobot" / "app" / "web" / "vendor" / "mathjax" / "tex-svg.js").read_text(
        encoding="utf-8"
    ) == "MathJax runtime"
    assert {
        path.relative_to(source): path.read_bytes()
        for path in source.rglob("*")
        if path.is_file()
    } == source_snapshot

    if variant == "full":
        assert (output / "assets" / "webui_screenshot.png").read_bytes() == b"docs-only"
        assert (output / "echobot" / "app" / "builtin_live2d" / "model.model3.json").exists()
        assert (output / "echobot" / "app" / "builtin_stage_backgrounds" / "stage.png").exists()
    elif variant == "standard":
        assert (output / "assets").is_dir()
        assert not any((output / "assets").iterdir())
        assert (output / "echobot" / "app" / "builtin_live2d" / "model.model3.json").exists()
        assert (output / "echobot" / "app" / "builtin_stage_backgrounds" / "stage.png").exists()
    else:
        assert (output / "assets").is_dir()
        assert not any((output / "assets").iterdir())
        assert (output / "echobot" / "app" / "builtin_live2d").is_dir()
        assert not any((output / "echobot" / "app" / "builtin_live2d").iterdir())
        assert (output / "echobot" / "app" / "builtin_stage_backgrounds").is_dir()
        assert not any((output / "echobot" / "app" / "builtin_stage_backgrounds").iterdir())


def test_runtime_asset_builder_rejects_unknown_variant_without_creating_output(
    tmp_path: Path,
) -> None:
    module = _load_module()
    source = tmp_path / "source"
    _write_source_tree(source)
    output = tmp_path / "output"

    with pytest.raises(ValueError, match="Unsupported runtime asset variant"):
        module.prepare_runtime_assets(source, output, variant="tiny")

    assert not output.exists()


def test_runtime_asset_builder_requires_an_empty_output_path(tmp_path: Path) -> None:
    module = _load_module()
    source = tmp_path / "source"
    _write_source_tree(source)
    output = tmp_path / "output"
    output.mkdir()
    (output / "do-not-delete").write_text("keep", encoding="utf-8")

    with pytest.raises(FileExistsError):
        module.prepare_runtime_assets(source, output, variant="standard")

    assert (output / "do-not-delete").read_text(encoding="utf-8") == "keep"


def test_docker_prepares_variant_assets_before_the_final_runtime_copy() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "AS runtime-assets" in dockerfile
    assert "ARG ECHOBOT_RUNTIME_VARIANT=standard" in dockerfile
    assert "COPY .ci/runtime-assets.py ./.ci/runtime-assets.py" in dockerfile
    assert "--variant \"$ECHOBOT_RUNTIME_VARIANT\"" in dockerfile
    assert "COPY --from=runtime-assets --chown=65532:65532 /runtime-assets/echobot ./echobot" in dockerfile
    assert "COPY --from=runtime-assets --chown=65532:65532 /runtime-assets/assets ./assets" in dockerfile
