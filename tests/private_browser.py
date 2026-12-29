"""Isolated authenticated UI checks. Every account and message is a fixture."""
import os

from playwright.sync_api import expect
from test_private_views import configure, headers
from test_session_efficiency import make_app


def test_private_tab_rechecks_account_after_offline_and_discards_stale_inputs(
    tmp_path, monkeypatch, browser_runtime, loopback_server,
):
    configure(monkeypatch)
    with loopback_server(make_app(tmp_path)) as site:
        browser = browser_runtime.chromium.launch(
            headless=True, executable_path=os.environ.get("ECHOBOT_CI_CHROMIUM") or None,
        )
        context = browser.new_context(locale="zh-TW", service_workers="block")
        try:
            context.route("**/*", lambda route: route.continue_()
                          if route.request.url.startswith(site + "/") else route.abort())
            context.set_extra_http_headers(headers("admin"))
            page = context.new_page()
            page.set_default_timeout(12000)
            requests = []
            page.on("request", lambda req: requests.append(req.url) if req.method == "POST" else None)
            assert context.request.post(site + "/api/sessions", headers=headers("admin"),
                                        data={"name": "private-first"}).ok
            page.goto(site + "/messenger?session_name=private-first")
            expect(page.locator("#messenger-session")).to_have_value("private-first")
            field = page.locator("#messenger-input")
            field.fill("synthetic unsent draft")
            assert page.evaluate("localStorage.getItem('echobot.web.session')") is None
            assert page.evaluate("!JSON.stringify([localStorage, sessionStorage]).includes('unsent draft')")
            for _ in range(5):
                context.set_offline(True)
                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
                expect(page.locator("#private-view-check button")).to_be_visible()
                expect(field).not_to_be_visible()
                context.set_offline(False)
                expect(field).to_be_visible()
                expect(field).to_have_value("synthetic unsent draft")
            context.set_extra_http_headers(headers("second"))
            with page.expect_navigation():
                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
            expect(field).to_have_value("")
            assert "private-first" not in page.url
            expect(page.locator("#messenger-session-select")).not_to_contain_text("private-first")
            assert not [url for url in requests if "/api/chat" in url]
            field.fill("new draft")
            context.set_extra_http_headers({})
            with page.expect_navigation() as logout:
                page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
            assert logout.value.status == 401
            assert "new draft" not in page.content()
        finally:
            context.close()
            browser.close()
