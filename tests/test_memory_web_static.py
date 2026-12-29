from __future__ import annotations

from pathlib import Path

from echobot.app.console_template import assemble_console
from locale_sources import LANGUAGES, catalogs
from css_imports import read_css_bundle


WEB_ROOT = Path(__file__).resolve().parents[1] / "echobot" / "app" / "web"


def _read(relative_path: str) -> str:
    return (WEB_ROOT / relative_path).read_text(encoding="utf-8")


def test_console_memory_panel_is_session_centered_and_non_persistent_catalog_copy() -> None:
    html = assemble_console(WEB_ROOT)
    app = _read("app.js")
    sessions = _read("features/sessions.js")
    memory = _read("features/memory.js")

    assert 'id="console-memory-panel"' in html
    assert 'id="memory-refresh-button"' in html
    assert 'id="memory-entry-list"' in html
    assert 'id="memory-search-result-list"' in html
    assert 'id="memory-search-input"' in html
    assert 'data-i18n-key="console.memoryHelp"' in html
    assert 'from "./features/memory.js' in app
    assert "createMemoryModule" in app
    assert "afterSessionChange: memory.afterSessionChange" in app
    assert "afterSessionChange" in sessions

    assert 'new URLSearchParams({' in memory
    assert 'scope_kind: "session"' in memory
    assert 'session_name: normalizedSession' in memory
    assert 'method: "POST"' in memory
    assert 'cache: "no-store"' in memory
    assert '"/api/memory/entries/insights"' in memory
    assert "createInsightRow" in memory
    assert 'method: "PATCH"' in memory
    assert 'method: "DELETE"' in memory
    assert "textContent = entry.content" in memory
    assert "let refreshGeneration = 0;" in memory
    assert "isCurrentRequest(generation, normalizedSession)" in memory
    assert "refreshGeneration += 1;" in memory
    assert "innerHTML" not in memory
    assert "/api/model" not in memory
    assert "/api/character" not in memory
    assert "/api/voice" not in memory
    assert "/api/live2d" not in memory


def test_console_memory_panel_has_complete_three_language_contract() -> None:
    key_sets = [set(catalogs(lang)["console"]) for lang in LANGUAGES]
    required = {
        "console.memoryTitle",
        "console.memoryHelp",
        "console.memoryLoading",
        "console.memoryLoadFailed",
        "console.memorySelectSession",
        "console.memoryEmpty",
        "console.memoryCount",
        "console.memoryAccept",
        "console.memoryReject",
        "console.memoryDelete",
        "console.memorySetExpiry",
        "console.memoryDeleteConfirm",
        "console.memoryStatus.pending",
        "console.memoryStatus.accepted",
        "console.memoryStatus.rejected",
        "console.memoryStatus.expired",
        "console.memorySearchPlaceholder",
        "console.memoryPreviewFailed",
        "console.memoryResultMetadata",
        "console.memorySelected",
        "console.memoryNotSelected",
        "console.memoryDuplicate",
        "console.memoryConflict",
        "console.memoryRetrieved",
    }

    for keys in key_sets:
        assert required <= keys


def test_console_memory_controls_have_responsive_wrapping_and_stable_targets() -> None:
    styles = read_css_bundle(WEB_ROOT / "styles", "panels.css")

    assert ".memory-entry-controls" in styles
    assert "flex-wrap: wrap" in styles
    assert ".memory-expiry-field" in styles
    assert ".memory-entry-row" in styles
    assert "overflow-wrap: anywhere" in styles
