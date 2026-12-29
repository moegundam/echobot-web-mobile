"""Join the fixed Console sections once, without a browser fetch or a Node runtime."""

import json
from pathlib import Path
import re


_SLOT = re.compile(r"^ *<!-- console:([a-z-]+) -->\n", re.MULTILINE)


def assemble_console(web: Path) -> str:
    shell = (web / "index.html").read_text(encoding="utf-8")
    parts = web / "console-parts"
    order = json.loads((parts / "order.json").read_text(encoding="utf-8"))
    slots = _SLOT.findall(shell)
    if not slots or slots != order or len(set(slots)) != len(slots):
        raise ValueError("Console placeholders must match the fixed section list exactly once")

    def read_part(match: re.Match) -> str:
        return (parts / f"{match[1]}.html").read_text(encoding="utf-8")

    html = _SLOT.sub(read_part, shell)
    if "<!-- console:" in html:
        raise ValueError("Unexpected or nested Console placeholder")
    return html
