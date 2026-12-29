from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1] / "echobot/app/web"


def test_channels_entry_uses_extracted_presentation_content() -> None:
    entry = (ROOT / "channels-app.js").read_text()
    module = (ROOT / "features/channel-text.js").read_text()
    assert 'import { CHANNEL_TEXT } from "./features/channel-text.js";' in entry
    assert "const channelText" not in entry
    assert "export const CHANNEL_TEXT" in module
    subprocess.run(["node", str(Path(__file__).with_name("channels_text.mjs"))],
                   check=True, timeout=10)
