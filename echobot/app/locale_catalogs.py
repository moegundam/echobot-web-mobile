"""Build the same page-specific ES modules as the offline bundle, once at startup."""

import json
from pathlib import Path


LANGUAGES = {"en": "en", "zh-Hant": "zhHant", "zh-Hans": "zhHans"}


def _unique(pairs):
    entries = {}
    for key, value in pairs:
        if key in entries:
            raise ValueError(f"Duplicate translation key: {key}")
        entries[key] = value
    return entries


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique)


def read_catalogs(root: Path, language: str, pages: dict) -> dict[str, dict]:
    """Shared controls and one or more feature files per page, plus the legacy full catalog."""
    names = {"shared"}
    for group_names in pages.values():
        names.update(group_names)
    groups = {}
    full = {}
    for name in sorted(names):
        group = _read(root / language / f"{name}.json")
        overlap = group.keys() & full.keys()
        if overlap:
            raise ValueError(f"Duplicate translation keys in {language}/{name}: {sorted(overlap)}")
        groups[name] = group
        full.update(group)
    catalogs = {"all": full}
    for scope, names in pages.items():
        catalog = groups["shared"].copy()
        for name in names:
            catalog.update(groups[name])
        catalogs[scope] = catalog
    return catalogs


def locale_modules(web: Path) -> dict[str, bytes]:
    root = web / "i18n"
    pages = _read(root / "pages.json")
    shell = (web / "shell-i18n.js").read_text(encoding="utf-8")
    modules = {}
    for scope in pages:
        source = shell.replace("./i18n/catalog-", f"./i18n/{scope}/catalog-")
        modules[f"shell-i18n.js?scope={scope}"] = source.encode()
    for language, symbol in LANGUAGES.items():
        for scope, catalog in read_catalogs(root, language, pages).items():
            prefix = "i18n/" if scope == "all" else f"i18n/{scope}/"
            data = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
            modules[f"{prefix}catalog-{language}.js"] = f"export const {symbol} = {data};\n".encode()
    return modules
