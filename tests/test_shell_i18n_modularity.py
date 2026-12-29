from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from echobot.app.console_template import assemble_console
from echobot.app.locale_catalogs import locale_modules, read_catalogs
from locale_sources import LANGUAGES, PAGES, catalogs


REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_ROOT = REPO_ROOT / "echobot" / "app" / "web"
I18N_ROOT = WEB_ROOT / "i18n"


def test_shell_i18n_keeps_catalog_contract_without_eager_non_english_imports() -> None:
    modules = locale_modules(WEB_ROOT)
    english = catalogs("en")
    assert len(english["all"]) >= 1243
    expected = {"shared", *(name for names in PAGES.values() for name in names)}
    for language, symbol in LANGUAGES.items():
        files = (I18N_ROOT / language).glob("*.json")
        assert {file.stem for file in files} == expected
        translations = catalogs(language)
        for scope, entries in translations.items():
            assert entries.keys() == english[scope].keys()
            prefix = "i18n/" if scope == "all" else f"i18n/{scope}/"
            source = modules[prefix + f"catalog-{language}.js"].decode()
            assert source.startswith(f"export const {symbol} = ")
            assert json.loads(source.split(" = ", 1)[1].rstrip(";\n")) == entries


def test_shell_i18n_facade_stays_small_and_preserves_public_entrypoint() -> None:
    source = (WEB_ROOT / "shell-i18n.js").read_text(encoding="utf-8")

    assert len(source.splitlines()) < 500
    assert re.search(r'import \{ en \} from "\./i18n/catalog-en\.js(?:\?[^\"]+)?";', source)
    assert 'import("./i18n/catalog-zh-Hant.js' in source
    assert 'import("./i18n/catalog-zh-Hans.js' in source
    assert 'import { zhHant }' not in source
    assert 'import { zhHans }' not in source
    assert "export function initShellI18n" in source
    assert "export const TRANSLATIONS" not in source
    assert "fetch(" not in source
    assert "languageRequestGeneration" in source
    assert "loadLanguageCatalog" in source

    importers = [
        path
        for path in WEB_ROOT.rglob("*.js")
        if path.name != "shell-i18n.js" and "vendor" not in path.parts
    ]
    assert any('from "./shell-i18n.js' in path.read_text(encoding="utf-8") for path in importers)


def test_locale_catalogs_preserve_placeholder_semantics() -> None:
    def placeholders(language):
        return {
            key: sorted(re.findall(r"\{([A-Za-z0-9_]+)\}", value))
            for key, value in catalogs(language)["all"].items()
        }

    assert placeholders("en") == placeholders("zh-Hant") == placeholders("zh-Hans")


def test_all_literal_i18n_references_exist_in_catalogs() -> None:
    keys = catalogs("en")["all"]
    literal_call = re.compile(
        r'(?<![A-Za-z0-9_])(?:i18n\.)?t\(\s*["\x27]([^"\x27]+)["\x27]',
    )
    references: dict[str, set[str]] = {}
    for path in WEB_ROOT.rglob("*.js"):
        if "vendor" in path.parts:
            continue
        for key in literal_call.findall(path.read_text(encoding="utf-8")):
            references.setdefault(key, set()).add(path.relative_to(WEB_ROOT).as_posix())

    missing = {
        key: sorted(paths)
        for key, paths in references.items()
        if key not in keys
    }
    assert not missing


def test_duplicate_key_detection_within_and_between_groups(tmp_path):
    folder = tmp_path / "en"
    folder.mkdir()
    (folder / "shared.json").write_text('{"same":"shared"}')
    for invalid in ('{"a":"A","a":"B"}', '{"same":"override"}'):
        (folder / "part.json").write_text(invalid)
        with pytest.raises(ValueError, match="Duplicate translation"):
            read_catalogs(tmp_path, "en", {"sample": ["part"]})


def test_page_scope_contains_all_literals_in_html_and_reachable_modules():
    by_page = catalogs("en")
    for page in WEB_ROOT.glob("*.html"):
        seen = set()

        def read_module(path):
            path = path.resolve()
            if path in seen or "vendor" in path.parts or path.name == "shell-i18n.js":
                return ""
            seen.add(path)
            source = path.read_text(encoding="utf-8")
            imports = re.findall(r"""(?:from\s*|import\s*\(?\s*)["'](\.[^"'?]+\.js)""", source)
            return source + "\n".join(read_module(path.parent / rel) for rel in imports)

        html = assemble_console(WEB_ROOT) if page.name == "index.html" else page.read_text(encoding="utf-8")
        entries = re.findall(r'src="/web/assets/([^"?]+\.js)', html)
        code = html + "\n".join(read_module(WEB_ROOT / script) for script in entries)
        scope, = set(re.findall(r'shell-i18n\.js\?[^"]*&scope=([a-z-]+)', code))
        literals = set(re.findall(r"""["'`]([a-zA-Z][\w.-]+\.[\w.-]+)["'`]""", code))
        required = literals & by_page["all"].keys()
        for prefix in re.findall(r"\bt\(`([\w.]+)\$\{", code):
            required.update(key for key in by_page["all"] if key.startswith(prefix))
        required.update(re.findall(r'data-i18n-[\w-]*key="([^"]+)"', html))
        assert required <= by_page[scope].keys(), (page, required - by_page[scope].keys())
