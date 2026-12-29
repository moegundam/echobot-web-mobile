"""Read the logical catalog independently of raw or compiled transport."""

import json
from pathlib import Path

from echobot.app.locale_catalogs import LANGUAGES, read_catalogs


ROOT = Path(__file__).resolve().parents[1] / "echobot/app/web/i18n"
PAGES = json.loads((ROOT / "pages.json").read_text(encoding="utf-8"))


def catalogs(language: str) -> dict[str, dict]:
    return read_catalogs(ROOT, language, PAGES)


def locale_sources():
    return [json.dumps(catalogs(lang)["all"], indent=2, ensure_ascii=False) for lang in LANGUAGES]
