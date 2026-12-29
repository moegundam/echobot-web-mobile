"""Run with the browser suite in a full clone. Both apps use disposable data."""
from html.parser import HTMLParser
import json
import re
from urllib.parse import urlsplit
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect

from ci_browser import browser_context, browser_runtime, origin, page
from echobot.app.web_pages import WEB_PAGE_ROUTES
from rc_baseline import ROOT, main_origin, main_tree


class Controls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.controls = set()
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        identifier = dict(attrs).get("id")
        if tag in {"input", "select", "textarea", "form", "button"} and identifier:
            self.controls.add((tag, identifier))


def read(url):
    with urlopen(url, timeout=10) as response:
        return response.read().decode()


def test_preserve_all_operations_models_and_errors(main_origin, origin):
    old, new = [json.loads(read(site + "/openapi.json")) for site in (main_origin, origin)]
    for name, schema in old["components"]["schemas"].items():
        assert new["components"]["schemas"][name] == schema, name
    for path, methods in old["paths"].items():
        for method, contract in methods.items():
            actual = new["paths"][path][method]
            if (path, method) == ("/api/sessions/{session_name}/configuration", "put"):
                assert actual["responses"].pop("204")["description"] == "Saved with Prefer: return=minimal"
            assert actual == contract, (path, method)


def test_previous_pages_and_controls(main_origin, origin, main_tree):
    assert (main_tree / "echobot/app/web_pages.py").read_bytes() == (ROOT / "echobot/app/web_pages.py").read_bytes()
    for entry in WEB_PAGE_ROUTES:
        previous, now = [Controls(read(site + entry.path)).controls for site in (main_origin, origin)]
        assert previous <= now, (entry.path, previous - now)


@pytest.mark.parametrize("language", ["en", "zh-Hans", "zh-Hant"])
def test_translation_keys_and_parameters(main_origin, origin, language):
    def catalog(site):
        js = read(f"{site}/web/assets/i18n/catalog-{language}.js")
        data = js[js.index("{"):js.rindex("}") + 1]
        return json.loads(re.sub(r",\s*}$", "}", data))

    previous, now = catalog(main_origin), catalog(origin)
    for key, message in previous.items():
        assert sorted(re.findall(r"{[^{}]+}", message)) == sorted(re.findall(r"{[^{}]+}", now[key])), key


def test_launch_defaults_mounts_and_identity(main_tree):
    paths = [
        ".env.example", "docker.env.example", ".env.local-tunnel.example",
        "echobot/config.py",
        "echobot/__main__.py", "echobot/runtime/bootstrap.py",
    ]
    paths.extend(p.relative_to(main_tree) for p in (main_tree / "echobot/cli").glob("*.py"))
    for path in paths:
        assert (main_tree / path).read_bytes() == (ROOT / path).read_bytes(), path
    for path in ("compose.yaml", "compose.production.yaml"):
        original = (main_tree / path).read_text()
        updated = original.replace(
            "cgr.dev/chainguard/nginx@sha256:28bbae890f8266882e75a83ab6a1472d276d2d014a8eeb63d1d2e6d6093b5ed4",
            "cgr.dev/chainguard/nginx@sha256:7cf40cf269df4e9368fa683b2d3a428d6fda4c456274100d25887c1d2b57a8d6",
        )
        assert updated != original and (ROOT / path).read_text() == updated, path
    before, after = [(tree / "Dockerfile").read_text() for tree in (main_tree, ROOT)]
    assert before[before.rindex("USER "):] == after[after.rindex("USER "):]
    assert "chown -R 65532:65532 /app" in after


@pytest.mark.parametrize("old_ui", [True, False], ids=["old-tab", "new-tab"])
def test_mixed_versions_do_not_replay_chat(page, main_origin, origin, old_ui):
    frontend, backend = (main_origin, origin) if old_ui else (origin, main_origin)
    name = "compat-old-tab" if old_ui else "compat-new-tab"
    assert page.request.post(backend + "/api/sessions", data={"name": name}).ok
    sends = []
    writes = []

    def mixed(route):
        path = urlsplit(route.request.url).path
        if path.startswith("/api/"):
            if path.startswith("/api/chat") and route.request.method == "POST":
                sends.append(path)
            if route.request.method in ("PUT", "PATCH", "DELETE"):
                writes.append(path)
            route.continue_()
        else:
            url = frontend + route.request.url[len(backend):]
            route.fulfill(response=route.fetch(url=url, max_redirects=0))

    page.route(backend + "/**", mixed)
    page.goto(backend + "/messenger?session_name=" + name)
    expect(page.locator("#messenger-session")).to_have_value(name)
    page.locator("#messenger-input").fill("ping")
    page.locator("#messenger-send").click()
    expect(page.locator("#messenger-messages")).to_contain_text("pong")
    expect(page.locator("#messenger-send")).to_be_enabled()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    # The old client only rendered live messages. A reload picks up the new
    # assets and must recover the one persisted exchange on either server.
    frontend = origin
    page.reload()
    expect(page.locator("#messenger-messages")).to_contain_text("pong")
    history = page.request.get(backend + "/api/sessions/" + name).json()["history"]
    assert [message["content"] for message in history] == ["ping", "pong"]
    assert len(sends) == 1 and not writes
