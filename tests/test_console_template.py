"""Both builds must ship one Console document with the same controls and access boundaries."""

import os
from pathlib import Path
import re
import shutil

from fastapi.testclient import TestClient
import pytest

from echobot.app.console_template import assemble_console
from test_session_efficiency import make_app


WEB = Path(__file__).resolve().parents[1] / "echobot/app/web"
ASSET = re.compile(r'((?:href|src)="/web/assets/)(?:dist/assets/)?[^"?]+\.(?:css|m?js)(?:\?[^"]*)?"')


def test_console_has_single_unique_controls_and_bounded_modules():
    page = assemble_console(WEB)
    ids = re.findall(r'\sid="([^"]+)"', page)
    assert len(ids) == len(set(ids)) >= 188
    assert "<!-- console:" not in page
    assert "/web/assets/console-parts/" not in page
    parts = list((WEB / "console-parts").glob("*.html"))
    assert len(parts) >= 6
    for part in [WEB / "index.html", *parts]:
        assert 0 < len(part.read_text(encoding="utf-8").splitlines()) <= 400
    if os.getenv("ECHOBOT_REQUIRE_WEB_BUNDLE") == "1":
        compiled = (WEB / "dist/index.html").read_text(encoding="utf-8")
        assert ASSET.sub("ASSET", compiled) == ASSET.sub("ASSET", page)


@pytest.mark.parametrize("marker", ["", "<!-- console:../unrelated -->", "<!-- console:session -->"])
def test_bad_or_missing_console_slot_fails_closed(tmp_path, marker):
    shutil.copytree(WEB / "console-parts", tmp_path / "console-parts")
    shell = (WEB / "index.html").read_text(encoding="utf-8")
    (tmp_path / "index.html").write_text(shell.replace("<!-- console:stage -->", marker), encoding="utf-8")
    with pytest.raises(ValueError):
        assemble_console(tmp_path)


def test_raw_console_both_aliases_and_static_entry_reuse_the_startup_document(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_WEB_BUNDLE", "0")
    expected = assemble_console(WEB)
    app = make_app(tmp_path)
    with TestClient(app) as client:
        original = Path.read_text

        def read(path, *args, **kwargs):
            assert "console-parts" not in path.parts and path.name != "index.html"
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
        for url in ("/web", "/console", "/web/assets/index.html"):
            response = client.get(url)
            assert response.status_code == 200
            assert response.text == expected
            assert "private" in response.headers["cache-control"]
        assert client.get("/web/assets/console-parts/stage.html").status_code == 404
