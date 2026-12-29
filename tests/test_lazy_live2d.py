from pathlib import Path

from echobot.app.console_template import assemble_console
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def test_engine_load_order_and_retry():
    subprocess.run(["node", "tests/lazy_live2d.mjs"], cwd=ROOT, check=True, timeout=15)


def test_live2d_expression_fetches_coalesce_and_failures_retry():
    subprocess.run(
        ["node", "tests/live2d_expression_performance.mjs"],
        cwd=ROOT,
        check=True,
        timeout=15,
    )


def test_live2d_vendor_scripts_are_not_eager_html_dependencies() -> None:
    web = ROOT / "echobot/app/web"
    for html in (assemble_console(web), (web / "stage.html").read_text(encoding="utf-8")):
        assert "vendor/pixi.min.js" not in html


def test_lazy_engine_is_used_after_a_stage_model_is_resolved() -> None:
    source = (ROOT / "echobot/app/web/features/stage/live2d.js").read_text()
    assert "if (!modelUrl)" in source
    assert "await ensureLive2DEngine()" in source
