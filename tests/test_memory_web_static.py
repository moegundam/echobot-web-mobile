from __future__ import annotations

import re
from pathlib import Path


WEB_ROOT = Path(__file__).resolve().parents[1] / "echobot" / "app" / "web"


def _read(relative_path: str) -> str:
    return (WEB_ROOT / relative_path).read_text(encoding="utf-8")


def _catalog_keys(relative_path: str) -> set[str]:
    return set(
        re.findall(
            r'^\s+"([^"]+)":\s*"',
            _read(relative_path),
            re.MULTILINE,
        )
    )


def test_console_memory_panel_is_session_centered_and_non_persistent_catalog_copy() -> None:
    html = _read("index.html")
    app = _read("app.js")
    sessions = _read("features/sessions.js")
    memory = _read("features/memory.js")

    assert 'id="console-memory-panel"' in html
    assert 'id="memory-refresh-button"' in html
    assert 'id="memory-entry-list"' in html
    assert 'data-i18n-key="console.memoryHelp"' in html
    assert 'from "./features/memory.js' in app
    assert "createMemoryModule" in app
    assert "afterSessionChange: memory.afterSessionChange" in app
    assert "afterSessionChange" in sessions

    assert 'new URLSearchParams({' in memory
    assert 'scope_kind: "session"' in memory
    assert 'session_name: normalizedSession' in memory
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
    catalog_paths = (
        "i18n/catalog-en.js",
        "i18n/catalog-zh-Hant.js",
        "i18n/catalog-zh-Hans.js",
    )
    key_sets = [_catalog_keys(path) for path in catalog_paths]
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
    }

    for keys in key_sets:
        assert required <= keys


def test_console_memory_controls_have_responsive_wrapping_and_stable_targets() -> None:
    styles = _read("styles/panels.css")

    assert ".memory-entry-controls" in styles
    assert "flex-wrap: wrap" in styles
    assert ".memory-expiry-field" in styles
    assert ".memory-entry-row" in styles
    assert "overflow-wrap: anywhere" in styles
