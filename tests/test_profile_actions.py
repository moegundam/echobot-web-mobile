"""Static contracts for compact, keyboard-safe profile actions."""
from pathlib import Path


WEB = Path(__file__).resolve().parents[1] / "echobot" / "app" / "web"


def read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


def test_character_secondary_actions_keep_save_and_preview_prominent():
    html = read("characters.html")
    app = read("characters-app.js")

    assert 'id="character-profile-save"' in html
    assert 'class="character-preview-primary"' in html
    assert 'id="character-profile-secondary-actions"' in html
    assert 'id="draft-copy"' in html and 'id="character-profile-export"' in html
    assert 'id="character-profile-delete"' in html
    assert html.index('id="character-profile-secondary-actions"') < html.index('id="draft-copy"')
    assert "initSecondaryActionMenu" in app


def test_model_common_fields_precede_advanced_settings_and_low_frequency_actions():
    html = read("models.html")
    app = read("models-app.js")

    assert 'id="model-profile-secondary-actions"' in html
    assert 'id="model-profile-advanced"' in html
    assert html.index('id="model-chat-provider"') < html.index('id="model-profile-advanced"')
    assert html.index('id="model-chat-model"') < html.index('id="model-profile-advanced"')
    assert html.index('id="model-chat-api-key"') > html.index('id="model-profile-advanced"')
    assert html.index('id="model-profile-delete"') > html.index('id="model-profile-secondary-actions"')
    assert "initSecondaryActionMenu" in app
