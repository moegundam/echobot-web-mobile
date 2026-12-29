from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1] / "echobot/app/web"


def test_review_center_uses_only_existing_review_endpoints() -> None:
    source = (ROOT / "features/review-center.js").read_text()
    assert "/api/memory/entries?review_status=pending" in source
    assert "/api/tool-approvals?status=pending" in source
    assert "/resume" not in source
    assert "window.confirm" in source
    assert "textContent" in source


def test_review_module_contract():
    subprocess.run(["node", "tests/review_center.mjs"], cwd=ROOT.parents[2], check=True, timeout=10)
