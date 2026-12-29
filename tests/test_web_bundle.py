"""Both compiled and raw modules remain usable during a rolling upgrade."""
from importlib import import_module
from pathlib import Path
import shutil

from fastapi.testclient import TestClient

from test_session_efficiency import make_app

factory = import_module("echobot.app.create_app")


def test_compiled_page_hashed_asset_and_rollback(tmp_path, monkeypatch):
    root = tmp_path / "web"
    assets = root / "dist" / "assets"
    assets.mkdir(parents=True)
    web = Path(__file__).resolve().parents[1] / "echobot/app/web"
    shutil.copyfile(web / "index.html", root / "index.html")
    shutil.copytree(web / "console-parts", root / "console-parts")
    shutil.copyfile(web / "shell-i18n.js", root / "shell-i18n.js")
    shutil.copytree(web / "i18n", root / "i18n")
    (root / "admin.html").write_text("source")
    (root / "dist" / "admin.html").write_text("compiled")
    (assets / "admin-app-B2TCQF44.mjs").write_text("export const ready=true;")
    monkeypatch.setattr(factory, "WEB_ASSETS_DIR", root)
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/admin").text == "compiled"
        url = "/web/assets/dist/assets/admin-app-B2TCQF44.mjs"
        script = client.get(url)
        assert script.status_code == 200 and "immutable" in script.headers["cache-control"]
        assert "immutable" not in client.get("/admin").headers.get("cache-control", "")
        assert "immutable" not in client.get("/api/health").headers.get("cache-control", "")
    monkeypatch.setenv("ECHOBOT_WEB_BUNDLE", "0")
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/admin").text == "source"


def test_ci_produces_the_same_bundle_as_the_runtime_image():
    root = Path(__file__).resolve().parents[1]
    ci = (root / ".gitlab-ci.yml").read_text()
    docker = (root / "Dockerfile").read_text()
    assert "node .ci/web-bundle.mjs" in ci and "node .ci/web-bundle.mjs" in docker
    assert "echobot/app/web/dist/" in ci
    assert "ECHOBOT_REQUIRE_WEB_BUNDLE=1" in ci
    assert "esbuild" in (root / ".ci/package-lock.json").read_text()
