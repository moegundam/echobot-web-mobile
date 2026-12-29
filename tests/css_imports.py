from pathlib import Path
import re


def read_css_bundle(styles: Path, entry: str) -> str:
    """Expand local CSS imports in source order for static selector tests."""
    source = (styles / entry).read_text(encoding="utf-8-sig")
    imports = re.findall(r'@import "\.\/([^?" ]+)', source)
    if not imports:
        return source
    return "".join(read_css_bundle(styles, name) for name in imports)
