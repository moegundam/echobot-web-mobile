from pathlib import Path


ROOT = Path(__file__).resolve().parents[1] / "echobot/app/web/styles"


def test_shell_and_panel_entrypoints_preserve_module_order() -> None:
    shell = (ROOT / "shell-pages.css").read_text()
    panels = (ROOT / "panels.css").read_text()
    assert shell.splitlines() == [f'@import "./{name}.css?v=css-modules-2";' for name in (
        "shell-foundation", "shell-stage-messenger", "shell-profiles", "shell-sessions",
    )]
    assert panels.splitlines() == [f'@import "./{name}.css?v=css-modules-2";' for name in (
        "panels-layout", "panels-conversation", "panels-runtime",
    )]
