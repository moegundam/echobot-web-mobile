"""Static contracts for the compact session management actions."""

from pathlib import Path


WEB = Path(__file__).resolve().parents[1] / "echobot" / "app" / "web"


def test_session_creation_keeps_advanced_routing_and_channel_fields_disclosed():
    html = (WEB / "sessions.html").read_text(encoding="utf-8")

    assert 'id="sessions-create-advanced"' in html
    assert 'data-i18n-key="sessions.advancedOptions"' in html
    advanced = html.split('id="sessions-create-advanced"', 1)[1].split("</details>", 1)[0]
    for field in (
        'id="sessions-create-route-mode"',
        'id="sessions-create-channel-type"',
        'id="sessions-create-channel-integration"',
    ):
        assert field in advanced
