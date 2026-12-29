from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_messenger_exposes_a_stop_control_and_aborts_active_stream() -> None:
    page = (ROOT / "echobot/app/web/messenger.html").read_text()
    app = (ROOT / "echobot/app/web/messenger-app.js").read_text()
    assert 'id="messenger-stop"' in page
    assert "activeChatAbortController?.abort()" in app
    assert "messengerSendToken += 1" in app


def test_stage_supports_text_and_energy_friendly_rendering() -> None:
    page = (ROOT / "echobot/app/web/stage.html").read_text()
    app = (ROOT / "echobot/app/web/stage-app.js").read_text()
    live2d = (ROOT / "echobot/app/web/features/stage/live2d.js").read_text()
    assert 'id="stage-render-mode"' in page
    assert 'value="text"' in page
    assert "setRenderMode" in app
    assert "visibilitychange" in app
    assert "ticker.stop" in live2d
    assert "ticker.maxFPS = renderMode === \"energy\" ? 24" in live2d
    assert "renderMode === \"text\"" in live2d


def test_mobile_behavior():
    import subprocess

    subprocess.run(["node", "tests/mobile_stage_controls.mjs"], cwd=ROOT, check=True, timeout=15)
