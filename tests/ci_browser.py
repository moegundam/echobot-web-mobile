"""Opt-in Chromium CI checks against a loopback app with synthetic data only."""
from __future__ import annotations

from contextlib import contextmanager
import os
import json
from pathlib import Path
import socket
from threading import Thread
from time import monotonic, sleep
from urllib.parse import urlsplit

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from echobot.models import LLMMessage
from scripts.browser_smoke import DEFAULT_PAGES, DEFAULT_VIEWPORTS, Viewport, _check_page
from admin_speed_browser import (
    test_stage_coalesces_simultaneous_focus_and_visibility,
    test_admin_find_composition_deduplication_and_retry,
    test_model_monitor_recovers_from_unavailable_metrics,
)
from browser_assertions import pixel_difference, visible_targets
from test_session_efficiency import make_app
from private_browser import test_private_tab_rechecks_account_after_offline_and_discards_stale_inputs
from session_lifecycle_browser import test_page_exit_cancels_queries_and_restores_once
from rc_browser import (
    test_rc_draft_prompt_and_interrupted_reply_never_resubmit,
    test_rc_home_review_retry_preserves_context_and_focus,
    test_rc_model_save_is_distinct_from_verified_connection,
    test_rc_theme_reflow_and_keyboard,
    test_rc_twofold_reflow_on_every_page,
    test_rc_pending_load_and_session_draft_leave,
)


@pytest.fixture(scope="module")
def origin(tmp_path_factory):
    app = make_app(tmp_path_factory.mktemp("ci-browser"))
    with serve_loopback(app) as site:
        store = app.state.runtime.context.session_store
        session = store.create_session("ci-dialogue")
        session.history = [
            LLMMessage(role="user" if i % 2 == 0 else "assistant", content=f"測試訊息 {i}")
            for i in range(120)
        ]
        store.save_session(session)
        yield site


@pytest.fixture
def loopback_server():
    return serve_loopback


@contextmanager
def serve_loopback(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=port, access_log=False,
            log_level="warning", timeout_graceful_shutdown=3,
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = monotonic() + 20
            while not server.started:
                if not thread.is_alive() or monotonic() >= deadline:
                    pytest.fail("Isolated test server failed to start")
                sleep(0.05)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=8)
            assert not thread.is_alive(), "Test server did not shut down"


@pytest.fixture(scope="module")
def browser_runtime():
    with sync_playwright() as runtime:
        yield runtime


@pytest.fixture(scope="module")
def browser_context(origin, browser_runtime):
    runtime = browser_runtime
    blocked = set()

    def local_only(route):
        url = urlsplit(route.request.url)
        if f"{url.scheme}://{url.netloc}" == origin:
            route.continue_()
        else:
            blocked.add(url.scheme)
            route.abort()

    browser = runtime.chromium.launch(
        headless=True, executable_path=os.environ.get("ECHOBOT_CI_CHROMIUM") or None,
    )
    context = browser.new_context(locale="zh-TW", service_workers="block")
    context.route("**/*", local_only)
    context.add_init_script("""
        localStorage.setItem('echobot.stage.renderMode', 'text');
        localStorage.setItem('echobot.shell.language', 'zh-Hant');
    """)
    try:
        yield context
    finally:
        context.close()
        browser.close()
    assert not blocked, "Unexpected external resource in browser smoke"


# Finish the standalone engines before opening the shared Chromium context.
@pytest.mark.parametrize("engine", ("webkit", "firefox"))
def test_additional_engines_cover_management_and_conversation(engine, browser_runtime, origin):
    browser = getattr(browser_runtime, engine).launch(headless=True)
    context = browser.new_context(locale="zh-TW", service_workers="block")
    try:
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(origin + "/") else route.abort())
        context.add_init_script("localStorage.setItem('echobot.shell.language', 'zh-Hant')")
        page = context.new_page()
        page.bring_to_front()
        page.set_default_timeout(10000)
        for width, height in ((390, 844), (1280, 800)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto(origin + "/admin")
            expect(page.locator("#overview-recent")).to_contain_text("ci-dialogue")
            page.goto(origin + "/admin/sessions")
            page.locator("#sessions-search").fill("ci-dialogue")
            expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
            page.goto(origin + "/admin/characters")
            expect(page.locator("#character-profile-list button.is-selected")).to_be_visible()
            expect(page.locator("#character-profile-form")).to_have_attribute("aria-busy", "false")
            lab = page.locator("#tab-tests")
            expect(lab).to_have_text("試聊與版本")
            lab.click()
            expect(lab).to_have_attribute("aria-selected", "true")
            expect(page.locator("#version-save")).to_be_visible()
            page.goto(origin + "/messenger?session_name=ci-dialogue")
            expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)
            expect(page.locator("#messenger-send")).to_be_in_viewport()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    finally:
        context.close()
        browser.close()


@pytest.mark.parametrize("path", DEFAULT_PAGES)
@pytest.mark.parametrize("size", DEFAULT_VIEWPORTS)
def test_responsive_pages(browser_context, origin, path, size):
    output = os.environ.get("ECHOBOT_SCREENSHOTS")
    screenshots = Path(output) if output else None
    if screenshots:
        screenshots.mkdir(parents=True, exist_ok=True)
    failures = _check_page(
        browser_context, base_url=origin, page_path=path,
        viewport=Viewport.parse(size), screenshot_dir=screenshots,
    )
    assert not failures, failures


@pytest.fixture
def page(browser_context):
    tab = browser_context.new_page()
    tab.set_viewport_size({"width": 390, "height": 844})
    tab.set_default_timeout(8000)
    try:
        yield tab
    finally:
        tab.close()


def test_session_search_and_long_conversation(page, origin):
    page.goto(origin + "/admin/sessions")
    expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
    page.locator("#sessions-search").fill("missing-fixture")
    expect(page.locator("#sessions-list")).not_to_contain_text("ci-dialogue")
    page.locator("#sessions-search").fill("ci-dialogue")
    expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
    page.goto(origin + "/admin")
    history_requests = []
    page.on("request", lambda request: history_requests.append(urlsplit(request.url).path))
    page.locator('#overview-recent a[href="/messenger?session_name=ci-dialogue"]').click()
    rows = page.locator("#messenger-messages .message-bubble")
    expect(rows).to_have_count(60)
    expect(rows.first).to_have_text("測試訊息 60")
    page.locator("#messenger-load-older").click()
    expect(rows).to_have_count(120)
    assert history_requests.count("/api/sessions/ci-dialogue/history") == 2
    assert "/api/sessions/ci-dialogue" not in history_requests
    expect(rows.first).to_have_text("測試訊息 0")
    expect(page.locator("#messenger-load-older")).to_be_hidden()
    page.locator("#messenger-input").fill("ping")
    page.locator("#messenger-send").click()
    expect(rows.last).to_have_text("pong")
    expect(page.locator("#messenger-send")).to_be_enabled()
    page.evaluate("window.dispatchEvent(new Event('online'))")
    page.wait_for_function("""() => performance.getEntriesByType('resource')
        .some(e => e.name.includes('/ci-dialogue/sync?'))""")
    expect(rows).to_have_count(122)
    # Another client can ask exactly the same question. It must remain visible.
    response = page.request.post(origin + "/api/chat/stream", data={
        "session_name": "ci-dialogue", "prompt": "ping", "route_mode": "chat_only",
    })
    assert response.ok
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(rows).to_have_count(124, timeout=2500)
    page.reload()
    expect(rows).to_have_count(60)
    expect(rows.last).to_have_text("pong")


# Decoded static bytes and request count, not unstable runner wall-clock thresholds.
@pytest.mark.parametrize(("path", "max_kib", "max_requests"), [
    ("/admin", 350, 14),
    ("/messenger", 430, 33),
    ("/stage", 450, 33),
    ("/console", 1950, 90),
])
def test_static_load_budget(page, origin, path, max_kib, max_requests, request):
    page.goto(origin + path, wait_until="load")
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    if path == "/stage":
        expect(page.locator("#stage-render-mode")).to_have_value("text")
    compiled = page.locator('script[type=module][src^="/web/assets/dist/assets/"]').first
    if os.getenv("ECHOBOT_REQUIRE_WEB_BUNDLE") == "1":
        expect(compiled).to_be_attached()
    if compiled.count():
        if path == "/console":
            max_requests = 35
    elif path == "/admin":
        # Raw rollback mode loads the split styles, navigation and review modules individually.
        max_requests = 21
    metrics = page.evaluate(r"""() => {
        const entries = performance.getEntriesByType('resource')
            .filter(e => new URL(e.name).pathname.startsWith('/web/assets/'));
        const navigation = performance.getEntriesByType('navigation')[0];
        const files = [navigation, ...entries];
        return {
            bytes: files.reduce((sum, item) => sum + item.decodedBodySize, 0),
            requests: files.length,
            engine: entries.filter(e => /vendor\/(pixi|cubism|live2dcubismcore)/.test(e.name)).length,
            missing: files.filter(item => !item.decodedBodySize).length,
        };
    }""")
    if path == "/stage":
        assert metrics["engine"] == 0
    if compiled.count() and os.getenv("ECHOBOT_REQUIRE_WEB_BUNDLE") == "1":
        # Measure only locale code in chunks actually requested by this page.
        contributions = json.loads(Path("ci-output/locale-map.json").read_text())
        chunks = page.evaluate("""() => performance.getEntriesByType('resource')
            .map(entry => new URL(entry.name).pathname)
            .filter(url => url.endsWith('.mjs'))""")
        assert chunks and set(chunks) <= contributions.keys()
        metrics["locale_bytes"] = sum(contributions[url] for url in set(chunks))
        assert metrics["locale_bytes"] > 0
        if path in ("/admin", "/messenger"):
            # Phase 13 loaded 141,302 decoded translation bytes on each page.
            assert metrics["locale_bytes"] * 10 <= 141_302 * 7, metrics
    request.node.user_properties.extend(metrics.items())
    print(path, metrics)
    assert metrics["missing"] == 0 and metrics["requests"] > 1, metrics
    assert metrics["requests"] <= max_requests and metrics["bytes"] <= max_kib * 1024, metrics


def test_home_resumes_real_conversation_without_creating_or_switching_sessions(page, origin):
    writes = []
    page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)
    page.goto(origin + "/admin")
    start = page.locator("#setup-primary")
    expect(start).to_have_attribute("href", "/messenger?session_name=ci-dialogue")
    expect(start).to_have_text("繼續對話")
    expect(page.locator("#overview-memory")).to_be_visible()
    assert not writes
    start.click()
    expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)


def test_home_setup_is_read_only_recoverable_and_optional(page, origin):
    overview = {"recent": [], "setup": None, "pending_memory": 3, "pending_tools": 0}
    page.route("**/api/admin/overview", lambda route: route.fulfill(json=overview))
    page.goto(origin + "/admin")
    expect(page.locator("#setup-retry")).to_be_visible()
    expect(page.locator("#setup-primary")).to_be_hidden()
    expect(page.locator("#overview-memory")).to_have_text("3")
    overview["setup"] = {"step": "model", "session": None}
    page.locator("#setup-retry").click()
    expect(page.locator("#setup-primary")).to_have_attribute("href", "/admin/models?setup=1")
    expect(page.locator("#setup-track [aria-current=step]")).to_have_count(1)
    page.locator("#setup-skip").click()
    expect(page.locator("#setup-track")).to_be_hidden()
    page.locator("#setup-reopen").click()
    expect(page.locator("#setup-track")).to_be_visible()
    page.locator("#setup-primary").click()
    expect(page).to_have_url(origin + "/admin/models?setup=1")


def test_management_first_screen_keyboard_and_quick_find(page, origin):
    page.goto(origin + "/admin")
    expect(page.locator("#overview-memory")).to_be_visible()
    assert page.locator("#overview-memory").bounding_box()["y"] < 420
    expect(page.locator("#overview-recent article").first).to_be_visible()
    assert page.locator("#overview-recent article").first.bounding_box()["y"] < 590
    expect(page.locator(".shell-language-select")).to_be_visible()
    find = page.locator("#admin-find")
    find.fill("ci-dialogue")
    result = page.locator('#admin-matches a[href="/messenger?session_name=ci-dialogue"]')
    expect(result).to_be_visible()
    find.press("ArrowDown")
    expect(result).to_be_focused()
    result.press("Escape")
    expect(find).to_be_focused()
    expect(page.locator("#admin-matches")).to_be_hidden()
    more = page.locator("#admin-more")
    visible_targets(page.locator("#admin-find, #admin-more"))
    more.click()
    expect(page.locator("#admin-menu")).to_be_visible()
    page.keyboard.press("Escape")
    expect(more).to_be_focused()
    page.set_viewport_size({"width": 1366, "height": 900})
    expect(page.locator("#admin-rail")).to_be_visible()
    expect(more).to_be_hidden()


def test_session_and_chat_workspace_fit_small_phones(page, origin):
    page.goto(origin + "/admin/sessions")
    expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
    assert page.locator("#sessions-list").bounding_box()["y"] <= 400
    expect(page.locator("#sessions-create-form")).to_be_hidden()
    page.locator("#sessions-new").click()
    expect(page.locator("#sessions-create-name")).to_be_visible()
    page.locator("#sessions-new").click()
    expect(page.locator("#sessions-create-form")).to_be_hidden()
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)
    expect(page.locator("#messenger-load-older")).to_be_visible()
    for width, height in ((390, 844), (320, 580), (420, 460)):
        page.set_viewport_size({"width": width, "height": height})
        messages = page.locator("#messenger-messages").bounding_box()
        composer = page.locator("#messenger-form").bounding_box()
        assert messages["height"] >= (535 if height == 844 else 95)
        assert messages["y"] + messages["height"] <= composer["y"]
        assert composer["y"] + composer["height"] <= height
        expect(page.locator("#messenger-send")).to_be_in_viewport()


@pytest.mark.parametrize("width,height", [(734, 343), (863, 360)])
def test_landscape_chat_keeps_draft_and_send_control_visible(page, origin, width, height):
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    expect(page.locator("#messenger-load-older")).to_be_visible()
    draft = page.locator("#messenger-input")
    draft.fill("保留草稿")
    for w, h in ((width, height), (390, 844)):
        page.set_viewport_size({"width": w, "height": h})
        expect(draft).to_have_value("保留草稿")
        expect(page.locator("#messenger-send")).to_be_in_viewport(ratio=1)
        expect(page.locator("#messenger-tools")).to_be_in_viewport(ratio=1)
        assert page.locator("#messenger-messages").bounding_box()["height"] >= 95
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    draft.press("Tab")
    expect(page.locator("#messenger-send")).to_be_focused()


def test_character_workspace_tab_navigation_and_isolated_preview(page, origin):
    page.goto(origin + "/admin/characters")
    expect(page.locator("#character-profile-list button").first).to_be_visible()
    prompt = page.locator("#character-prompt")
    expect(prompt).to_be_visible(timeout=1800)
    assert prompt.bounding_box()["y"] < 615
    tabs = page.locator("#character-tabs [role=tab]")
    expect(tabs).to_have_count(5)
    tabs.nth(1).press("ArrowRight")
    expect(page.locator("#character-llm-model")).to_be_visible()
    tabs.nth(3).click()
    expect(page.locator("#character-emotion-map-add")).to_be_visible()
    tabs.nth(4).click()
    expect(page.locator("#trial-message")).to_be_visible()
    expect(page.locator("#version-save")).to_be_visible()


def test_character_tab_choice_survives_a_late_initial_profile(page, origin):
    pending = []
    page.route(origin + "/api/character-profiles", lambda route: pending.append(route))
    with page.expect_request(origin + "/api/character-profiles"):
        page.goto(origin + "/admin/characters", wait_until="domcontentloaded")
    tabs = page.locator("#character-tabs")
    expect(tabs.locator("[aria-selected=true]")).to_have_count(1)
    tabs.locator("[aria-selected=true]").press("End")
    lab = page.locator("#tab-tests")
    expect(lab).to_be_focused()
    expect(lab).to_have_attribute("aria-selected", "true")
    expect(page.locator("#character-profile-form")).to_have_attribute("aria-busy", "true")
    expect(page.locator("#trial-message")).to_be_disabled()
    expect(page.locator("#version-save")).to_be_disabled()
    assert len(pending) == 1
    pending[0].continue_()
    expect(page.locator("#character-profile-list button.is-selected")).to_be_visible()
    expect(page.locator("#character-profile-form")).to_have_attribute("aria-busy", "false")
    expect(page.locator("#trial-message")).to_be_enabled()
    expect(lab).to_have_attribute("aria-selected", "true", timeout=1500)
    expect(lab).to_be_focused()
    expect(page.locator("#version-save")).to_be_visible()


def test_review_requires_confirmation_and_honors_revision(page, origin):
    decisions = []

    def memory(route):
        if route.request.method == "PATCH":
            decisions.append(route.request.post_data_json)
            return route.fulfill(json={})
        route.fulfill(json={"entries": [] if decisions else [{
            "memory_id": "sample", "source_kind": "note", "review_status": "pending",
            "content": "<strong>synthetic</strong>", "revision": 7,
        }]})

    page.route("**/api/memory/entries**", memory)
    page.goto(origin + "/admin#review-memory")
    review = page.locator("#review-center")
    expect(review).to_be_visible(timeout=1800)
    review.locator("summary").click()
    expect(review.locator("pre")).to_contain_text("<strong>synthetic</strong>")
    first = review.locator(".review-center-actions button").first
    page.once("dialog", lambda dialog: dialog.dismiss())
    first.click()
    assert not decisions
    page.once("dialog", lambda dialog: dialog.accept())
    first.click()
    expect(review.locator("article")).to_have_count(0)
    assert decisions == [{"action": "accept", "expected_revision": 7}]


def test_version_restore_changes_only_the_draft(page, origin):
    base = origin + "/api/character-profiles"
    role = "ci-version"
    assert page.request.post(base, data={"name": role, "prompt": "initial draft"}).ok
    page.goto(origin + "/admin/characters?character=" + role)
    prompt = page.locator("#character-prompt")
    expect(prompt).to_have_value("initial draft")
    page.locator("#tab-tests").click()
    page.locator("#version-save").click()
    expect(page.locator("#version-select option")).to_have_count(1)
    assert page.request.patch(base + "/" + role, data={"prompt": "revised draft"}).ok
    page.reload()
    expect(prompt).to_have_value("revised draft")
    page.locator("#tab-tests").click()
    page.locator("#version-load").click()
    expect(prompt).to_have_value("initial draft")
    expect(page.locator("#character-profile-form")).to_have_attribute("data-dirty", "true")
    assert page.request.get(base + "/" + role).json()["prompt"] == "revised draft"


def test_tool_review_never_resumes_the_job(page, origin):
    decisions = []

    def tools(route):
        if route.request.method == "POST":
            decisions.append(urlsplit(route.request.url).path)
            return route.fulfill(json={})
        route.fulfill(json={"approvals": [] if decisions else [{
            "approval_id": "tool1", "tool_name": "sample", "session_name": "ci-dialogue",
            "job_id": "ci-job", "status": "pending", "required_actor_role": "admin",
        }]})

    page.route("**/api/tool-approvals**", tools)
    page.goto(origin + "/admin#review-tools")
    expect(page.locator("#review-center article")).to_contain_text("ci-dialogue")
    assert not decisions
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#review-center .review-center-actions button").first.click()
    expect(page.locator("#review-center article")).to_have_count(0)
    assert decisions == ["/api/tool-approvals/tool1/approve"]


def test_model_dashboard_needs_no_inference_and_projects_budget(page, origin):
    calls = []
    page.on("request", lambda request: calls.append(urlsplit(request.url).path))
    page.goto(origin + "/admin/models?session_name=ci-dialogue")
    root = page.locator("#model-monitor")
    expect(root).to_be_attached(timeout=1500)
    root.locator("summary").click()
    expect(page.locator("#budget-session")).to_have_value("ci-dialogue")
    page.locator("#budget-window").fill("256")
    page.locator("#budget-reserve").fill("240")
    page.locator("#budget-calculate").click()
    expect(page.locator("#budget-result")).to_have_attribute("data-state", "excess")
    expect(page.locator("#metrics-body tr")).to_have_count(4)
    assert "/api/admin/local-models/probe" not in calls
    assert "/api/admin/local-models" not in calls


def test_private_pwa_offline_no_resubmit_or_private_cache(browser_runtime, origin):
    browser = browser_runtime.chromium.launch(
        headless=True, executable_path=os.environ.get("ECHOBOT_CI_CHROMIUM") or None,
    )
    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        page = context.new_page()
        page.set_default_timeout(8000)
        sends = []
        page.on("request", lambda req: sends.append(req.url) if "/api/chat" in req.url else None)
        page.goto(origin + "/messenger")
        expect(page.locator('link[rel=manifest]')).to_be_attached(timeout=2000)
        page.wait_for_function("navigator.serviceWorker.controller !== null", timeout=8000)
        expect(page.locator("#messenger-input")).to_be_enabled()
        context.set_offline(True)
        page.wait_for_function("!navigator.onLine")
        page.locator("#messenger-input").fill("private-unsent-fixture")
        page.locator("#messenger-send").click()
        expect(page.locator("#messenger-input")).to_have_value("private-unsent-fixture")
        context.set_offline(False)
        page.wait_for_function("navigator.onLine")
        expect(page.locator("#messenger-input")).to_have_value("private-unsent-fixture")
        assert not sends
        context.set_offline(True)
        page.reload()
        expect(page.locator("#echobot-offline")).to_be_visible()
        assert "private-unsent-fixture" not in page.locator("body").inner_text()
        assert page.evaluate("caches.keys()") == []
        assert page.evaluate("fetch('/api/admin/overview').then(() => false, () => true)")
        context.set_offline(False)
        page.locator("#offline-retry").click()
        expect(page.locator("#messenger-input")).to_be_visible()
        assert not sends
    finally:
        context.close()
        browser.close()


def test_setup_skip_preserves_the_form_and_never_elevates_access(page, origin):
    page.goto(origin + "/admin/sessions?setup=1#new")
    draft = page.locator("#sessions-create-name")
    draft.fill("untouched draft")
    page.locator(".setup-progress-skip").click()
    expect(page).to_have_url(origin + "/admin/sessions#new")
    expect(draft).to_have_value("untouched draft")
    expect(page.locator("#setup-progress")).to_have_count(0)
    expect(page.locator('#sessions-list a[href="/messenger?session_name=ci-dialogue"]')).to_be_visible()

    page.route("**/api/access", lambda route: route.fulfill(json={"role": "user"}))
    page.goto(origin + "/messenger?setup=1&session_name=ci-dialogue")
    expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)
    expect(page.locator("#setup-progress")).to_have_count(0)
    expect(page.locator('[href="/admin"]')).to_be_hidden()


def test_setup_follows_existing_pages_until_explicit_first_message(page, origin):
    writes = []
    page.on("request", lambda req: writes.append(urlsplit(req.url).path) if req.method != "GET" else None)
    page.goto(origin + "/admin/models?setup=1")
    forward = page.locator("#setup-progress .setup-progress-next")
    for path in ("/admin/characters?setup=1", "/admin/sessions?setup=1#new"):
        forward.press("Enter")
        expect(page).to_have_url(origin + path)
    expect(forward).to_be_hidden()
    page.locator("#sessions-create-name").fill("guided-chat")
    assert not writes
    page.locator("#sessions-create").click()
    expect(forward).to_have_attribute("href", "/messenger?setup=1&session_name=guided-chat")
    expect(forward).to_be_focused()
    forward.press("Enter")
    expect(page.locator("#messenger-session-select")).to_have_value("guided-chat")
    expect(page.locator("#messenger-send")).to_be_in_viewport()
    expect(forward).to_have_attribute("href", "/admin")
    assert writes == ["/api/sessions"]
    page.locator("#messenger-input").fill("ping")
    page.locator("#messenger-send").click()
    expect(page.locator("#messenger-messages .message-bubble").last).to_have_text("pong")
    forward.click()
    expect(page.locator("#setup-primary")).to_have_attribute("href", "/messenger?session_name=guided-chat")


def test_accepted_memory_is_read_only_and_never_mixed_with_requests(page, origin):
    requests = []

    def memory(route):
        requests.append((route.request.method, route.request.url))
        route.fulfill(json={"entries": [
            {"memory_id": "old", "review_status": "accepted", "content": "already accepted", "source_kind": "note"},
            {"memory_id": "new", "review_status": "pending", "content": "new draft", "source_kind": "record"},
        ]})

    page.route("**/api/memory/entries**", memory)
    page.goto(origin + "/admin#review-memory")
    review = page.locator("#review-center")
    expect(review.locator("article")).to_have_count(1)
    expect(review.locator("pre")).to_have_text("new draft")
    review.locator('a[href="#review-accepted"]').press("Enter", timeout=2500)
    expect(review.locator("pre")).to_have_text("already accepted")
    expect(review.locator(".review-center-actions")).to_have_count(0)
    expect(review.locator('[aria-current="page"]')).to_have_text("已核准記憶")
    assert all(method == "GET" for method, _ in requests)
    assert "review_status=accepted" in requests[-1][1]
    page.route("**/api/tool-approvals**", lambda route: route.fulfill(status=403, json={}))
    review.locator('a[href="#review-tools"]').click()
    expect(review.locator("article")).to_have_count(0)
    expect(review.locator("[role=status]")).to_have_text("沒有權限查看這些項目。")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    review.locator('a[href="#admin-root"]').press("Enter")
    expect(review).to_be_hidden()
    expect(page.locator('.work-counts [href="#review-tools"]')).to_be_focused()


def test_session_secondary_controls_and_cancelled_deletion(page, origin):
    writes = []
    page.on("request", lambda req: writes.append(req.method) if req.method != "GET" else None)
    page.goto(origin + "/admin/sessions")
    card = page.locator(".session-admin-card").filter(has_text="ci-dialogue").first
    expect(card.locator('a[href="/messenger?session_name=ci-dialogue"]')).to_be_visible()
    more = card.locator('[data-session-action="more"]')
    expect(more).to_be_visible()
    assert more.bounding_box()["height"] >= 44
    expect(card.locator('[data-session-action="delete"]')).to_be_hidden()
    more.press("Enter")
    dialog = page.locator('dialog[open][data-session-actions-for]')
    expect(dialog).to_be_visible()
    for name in ("console", "edit", "rename", "delete"):
        expect(dialog.locator(f'[data-session-action="{name}"]')).to_be_visible()
    expect(dialog.locator('a[href="/stage?session_name=ci-dialogue"]')).to_be_visible()
    page.keyboard.press("Escape")
    expect(more).to_be_focused()
    more.click()
    prompts = []
    page.once("dialog", lambda box: (prompts.append(box.message), box.dismiss()))
    dialog.locator('[data-session-action="delete"]').click()
    assert len(prompts) == 1 and "ci-dialogue" in prompts[0] and "訊息" in prompts[0]
    expect(card).to_be_visible()
    more.click()
    dialog.locator('[data-session-action="edit"]').click()
    expect(page.locator("#sessions-edit-character")).to_be_focused()
    page.locator("#sessions-edit-cancel").click()
    expect(page.locator("#sessions-edit-form")).to_be_hidden()
    assert not writes


def test_session_creation_keeps_advanced_draft_on_small_screens(page, origin):
    page.goto(origin + "/admin/sessions#new")
    name = page.locator("#sessions-create-name")
    name.fill("trial-draft")
    route = page.locator("#sessions-create-route-mode")
    expect(route).to_be_hidden()
    summary = page.locator("#sessions-create-advanced summary")
    summary.press("Enter")
    expect(route).to_be_visible()
    route.select_option(index=1)
    selected = route.input_value()
    summary.press("Enter")
    for width, height in ((320, 568), (734, 343), (390, 428)):
        page.set_viewport_size({"width": width, "height": height})
        expect(name).to_have_value("trial-draft")
        page.locator("#sessions-create").scroll_into_view_if_needed()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    summary.press("Enter")
    expect(route).to_have_value(selected)


@pytest.mark.parametrize("kind", ["model", "character"])
def test_profile_actions_keyboard_dismissal_preserves_edits(page, origin, kind):
    query = ""
    if kind == "character":
        # The built-in default role is protected against editing.
        role = {"name": "ci-menu", "prompt": "saved"}
        assert page.request.post(origin + "/api/character-profiles", data=role).ok
        query = "?character=ci-menu"
    page.goto(origin + f"/admin/{kind}s" + query)
    menu = page.locator(f"#{kind}-profile-secondary-actions")
    control = menu.locator("summary")
    expect(page.locator(f"#{kind}-profile-list button.is-selected")).to_be_visible()
    if kind == "character":
        field = page.locator("#character-prompt")
        page.locator("#tab-tests").click()
        expect(page.locator(".character-preview-primary")).to_be_visible()
        page.locator("#tab-persona").click()
    else:
        field = page.locator("#model-chat-model")
        expect(page.locator("#model-chat-temperature")).to_be_hidden()
        page.locator("#model-profile-advanced summary").click()
        expect(page.locator("#model-chat-temperature")).to_be_visible()
    field.fill("unsaved")
    destructive = menu.locator(f"#{kind}-profile-delete")
    expect(destructive).to_be_hidden()
    control.press("Enter")
    expect(destructive).to_be_visible()
    page.keyboard.press("Escape")
    expect(destructive).to_be_hidden()
    expect(control).to_be_focused()
    control.click()
    field.click()
    expect(destructive).to_be_hidden()
    expect(field).to_have_value("unsaved")
    expect(page.locator(f"#{kind}-profile-form")).to_have_attribute("data-dirty", "true")


@pytest.mark.parametrize("path", DEFAULT_PAGES)
def test_each_page_switches_locales_without_untranslated_labels(page, origin, path):
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(origin + path)
    lang = page.locator("html")
    expect(lang).to_have_attribute("lang", "zh-Hant")
    if path == "/console":
        # Language initialization precedes the stage, session and voice controllers.
        # Exercise all controllers after the app has finished wiring them up.
        expect(page.locator("#connection-badge")).to_have_text("已連線", timeout=45_000)
    if path.startswith("/stage"):
        page.locator("#stage-menu-toggle").click()
    picker = page.locator(".shell-language-select:visible").first
    # The fully initialized Console continuously paints a software-rendered canvas in CI.
    click_timeout = 25_000 if path == "/console" else 8_000
    for language in ("en", "zh-Hans", "zh-Hant"):
        picker.click(timeout=click_timeout)
        option = page.locator(f'.shell-language-option[data-language-code="{language}"]:visible').first
        option.click(timeout=click_timeout)
        expect(lang).to_have_attribute("lang", language)
        if path == "/console":
            connected = {"en": "connected", "zh-Hans": "已连接", "zh-Hant": "已連線"}
            expect(page.locator("#connection-badge")).to_have_text(connected[language])
        assert page.evaluate("localStorage.getItem('echobot.shell.language')") == language
        untranslated = page.evaluate("""() => [...document.querySelectorAll('*')].flatMap(el => {
            const keys = Object.keys(el.dataset).filter(key => key.startsWith('i18n') && key.endsWith('Key'));
            const displayed = [el.textContent, el.title, el.placeholder, el.alt, el.getAttribute('aria-label')];
            return keys.map(key => el.dataset[key]).filter(key => key && displayed.includes(key));
        })""")
        assert not untranslated, (path, language, untranslated)


def test_missing_translation_chunk_falls_back_to_english_preserving_draft(page, origin):
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    draft = page.locator("#messenger-input")
    draft.fill("Keep this unsent text")
    picker = page.locator(".shell-language-select")
    blocked = []

    def unavailable(route):
        blocked.append(route.request.url)
        route.abort()

    # The previously unused language is the only new JS request for this action.
    page.route("**/web/assets/**", unavailable)
    picker.click()
    page.locator('[data-language-code="zh-Hans"][role=option]').click()
    expect(page.locator("html")).to_have_attribute("lang", "en")
    expect(page.locator("#messenger-send")).to_have_text("Send")
    expect(draft).to_have_value("Keep this unsent text")
    assert blocked and page.evaluate("localStorage.getItem('echobot.shell.language')") == "zh-Hant"
    picker.click()
    page.locator('[data-language-code="zh-Hant"][role=option]').click()
    expect(page.locator("html")).to_have_attribute("lang", "zh-Hant")
    expect(draft).to_have_value("Keep this unsent text")


def test_console_session_list_renders_in_batches_and_preserves_keyboard_access(page, origin):
    page.set_viewport_size({"width": 1280, "height": 900})
    config = page.request.get(origin + "/api/web/config").json()
    config["live2d"] = {"available": False, "models": []}
    active = config["session_name"]
    rows = [{"name": f"case-{n}", "message_count": n} for n in range(105)] + [{"name": active}]
    # Keep the session details outstanding even on a fast machine. The
    # connection badge alone does not mean the session selector is ready.
    pending = []
    page.route("**/api/sessions/*/runtime-context", lambda route: pending.append(route), times=1)
    page.route("**/api/web/config", lambda route: route.fulfill(json=config))
    page.route("**/api/sessions", lambda route: route.fulfill(json=rows))
    page.add_init_script("localStorage.setItem('echobot.web.session_sidebar_open', 'true')")
    with page.expect_request("**/api/sessions/*/runtime-context", timeout=25_000):
        page.goto(origin + "/console")
    cards = page.locator("#session-list .session-card")
    expect(cards).to_have_count(50)
    expect(page.locator("#session-list .session-card-active")).to_have_count(1)
    more = page.locator("#session-list-more")
    try:
        expect(page.locator("#session-list")).to_have_attribute("aria-busy", "true")
        expect(more).to_be_disabled()
    finally:
        pending[0].continue_()
    expect(page.locator("#connection-badge")).to_have_text("已連線", timeout=25_000)
    expect(page.locator("#session-list")).to_have_attribute("aria-busy", "false")
    expect(more).to_be_enabled()
    # A locale response can redraw the list between focus and keydown.
    more.evaluate("""button => {
        document.querySelector('[data-language-code="en"][role=option]').click();
        button.focus();
    }""")
    expect(page.locator("html")).to_have_attribute("lang", "en")
    expect(more).to_be_focused()
    page.keyboard.press("Enter")
    expect(cards).to_have_count(100)
    expect(cards.nth(50).locator("button")).to_be_focused()
    more.click()
    expect(cards).to_have_count(106)
    expect(more).to_have_count(0)
    assert set(cards.locator("button").evaluate_all("items => items.map(i => i.dataset.sessionName)")) == {
        row["name"] for row in rows
    }


def test_admin_paging_cancels_superseded_search_and_never_downloads_full_list(page, origin):
    from urllib.parse import parse_qs

    calls, delayed = [], []

    def paged(route):
        args = parse_qs(urlsplit(route.request.url).query)
        calls.append(args)
        query = args.get("q", [""])[0]
        if query == "stale":
            delayed.append(route)
            return
        number = int(args["page"][0])
        size = int(args["page_size"][0])
        count = 1 if query else 10_000
        start = (number - 1) * size
        items = [{"name": query or f"item-{i:05}", "role_name": "reader", "message_count": 1}
                 for i in range(start, min(start + size, count))]
        route.fulfill(json={"items": items, "total": count, "page": number,
                            "pages": (count + size - 1) // size, "page_size": size})

    full, aborted = [], []
    page.on("request", lambda req: full.append(req.url) if urlsplit(req.url).path == "/api/sessions" else None)
    page.on("requestfailed", lambda req: aborted.append(req.url) if "stale" in req.url else None)
    page.route("**/api/admin/sessions?*", paged)
    page.goto(origin + "/admin/sessions")
    cards = page.locator("#sessions-list .session-admin-card")
    expect(cards).to_have_count(50)
    expect(cards.first).to_contain_text("item-00000")
    assert len(calls) == 1 and calls[0]["page_size"] == ["50"]
    page.locator("#sessions-next").click()
    expect(cards.first).to_contain_text("item-00050")
    expect(cards).to_have_count(50)
    search = page.locator("#sessions-search")
    with page.expect_request("**/api/admin/sessions?*stale*"):
        search.fill("stale")
    search.fill("讀書")
    expect(cards).to_have_count(1)
    expect(cards.first).to_contain_text("讀書")
    assert calls[-1]["page"] == ["1"] and calls[-1]["q"] == ["讀書"]
    assert delayed and aborted
    # Release the intercepted request after observing the browser's cancellation.
    delayed[0].abort()
    with page.expect_response("**/api/admin/sessions?*mode=chat_only*"):
        page.locator("#sessions-filter").select_option("chat_only")
    expect(page.locator("#sessions-list")).to_have_attribute("aria-busy", "false")
    assert calls[-1]["mode"] == ["chat_only"]
    expect(cards.first).to_contain_text("讀書")
    assert not full


def test_admin_sessions_browser_rollback_keeps_the_original_list(page, origin):
    calls = []
    key = "echobot.performance.sessionList"
    page.goto(origin + "/api/access")
    previous = page.evaluate("key => localStorage.getItem(key)", key)
    page.evaluate("key => localStorage.setItem(key, 'off')", key)
    page.on("request", lambda req: calls.append(urlsplit(req.url).path))
    try:
        page.goto(origin + "/admin/sessions")
        expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
        assert calls.count("/api/sessions") == 1
        assert "/api/admin/sessions" not in calls
    finally:
        page.evaluate("""([key, old]) => old === null
            ? localStorage.removeItem(key) : localStorage.setItem(key, old)""", [key, previous])


@pytest.mark.parametrize("status", [403, 404, 503])
def test_admin_pagination_falls_back_only_for_an_older_server(page, origin, status):
    calls = []
    page.on("request", lambda req: calls.append(urlsplit(req.url).path))
    page.route("**/api/admin/sessions?*", lambda route: route.fulfill(
        status=status, json={"detail": "fixture unavailable"},
    ))
    page.goto(origin + "/admin/sessions")
    expect(page.locator("#sessions-list")).to_have_attribute("aria-busy", "false")
    assert calls.count("/api/admin/sessions") == 1
    if status == 404:
        expect(page.locator("#sessions-list")).to_contain_text("ci-dialogue")
        assert calls.count("/api/sessions") == 1
    else:
        expect(page.locator("#sessions-status")).to_contain_text("fixture unavailable")
        expect(page.locator("#sessions-list article")).to_have_count(0)
        assert "/api/sessions" not in calls


@pytest.mark.parametrize(("width", "height", "language"), [
    (320, 568, "en"), (568, 320, "en"), (734, 343, "zh-Hans"), (1366, 900, "zh-Hant"),
])
def test_session_menu_visual_and_keyboard_round_trip(page, origin, request, width, height, language):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(origin + "/admin/sessions")
    card = page.locator(".session-admin-card").filter(has_text="ci-dialogue").first
    expect(card).to_be_visible()
    if language != "zh-Hant":
        page.locator(".shell-language-select:visible").first.click()
        page.locator(f'.shell-language-option[data-language-code="{language}"]:visible').first.click()
    expect(page.locator("html")).to_have_attribute("lang", language)
    actions = card.locator(".session-admin-card-actions")
    primary = actions.locator("a")
    more = actions.locator("button")
    primary.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    page.mouse.move(0, 0)
    primary.focus()
    page.keyboard.press("Tab")
    expect(more).to_be_focused()
    visible_targets(actions.locator("a, button"))
    dialog = page.locator('dialog[open][data-session-actions-for="ci-dialogue"]')
    captures = []
    for turn in range(2):
        page.keyboard.press("Enter")
        expect(dialog).to_be_visible()
        controls = dialog.locator("a, button")
        expect(controls).to_have_count(6)
        expect(controls.first).to_be_focused()
        visible_targets(controls)
        shot = dialog.screenshot(animations="disabled")
        captures.append(shot)
        output = os.environ.get("ECHOBOT_FLOW_SCREENSHOTS")
        if output:
            Path(output).mkdir(parents=True, exist_ok=True)
            (Path(output) / f"actions-{width}x{height}-{language}-{turn}.png").write_bytes(shot)
        for action in ("console", "edit", "rename", "delete", "close-more"):
            page.keyboard.press("Tab")
            expect(dialog.locator(f'[data-session-action="{action}"]')).to_be_focused()
        page.keyboard.press("Escape" if turn == 0 else "Enter")
        expect(dialog).to_have_count(0)
        expect(more).to_be_focused()
    difference = pixel_difference(page, *captures)
    request.node.user_properties.append(("changed_pixel_fraction", difference))
    assert difference < 0.01


@pytest.mark.parametrize("role", ["user", "operator", "admin", "unavailable"])
def test_messenger_setup_links_match_access_and_fail_closed(page, origin, role):
    access = {"role": role, "can_access_console": role in {"admin", "operator"},
              "can_manage_admin": role == "admin"}
    page.route("**/api/access", lambda route: route.fulfill(
        status=503 if role == "unavailable" else 200, json=access,
    ))
    with page.expect_response(origin + "/api/access"):
        page.goto(origin + "/messenger?setup=1&session_name=ci-dialogue")
    expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)
    expect(page.locator("#setup-progress")).to_have_count(int(role == "admin"))
    for selector, allowed in (("[data-admin-only]", role == "admin"),
                              ("[data-operator-only]", role in {"admin", "operator"})):
        links = page.locator(selector)
        assert links.count() > 0
        for link in links.all():
            expect(link).to_have_js_property("hidden", not allowed)


def test_messenger_keyboard_toolbar_preserves_composer_pixels_and_draft(page, origin, request):
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    expect(page.locator("#messenger-messages .message-bubble")).to_have_count(60)
    draft = page.locator("#messenger-input")
    draft.fill("保留草稿")
    toggle = page.locator("#messenger-tools")
    toggle.focus()
    composer = page.locator("#messenger-form")
    visible_targets(page.locator("#messenger-input, #messenger-send, #messenger-tools"))
    before = composer.screenshot(animations="disabled")
    for expanded in ("true", "false"):
        page.keyboard.press("Enter")
        expect(toggle).to_have_attribute("aria-expanded", expanded)
        expect(toggle).to_be_focused()
        expect(draft).to_have_value("保留草稿")
    visible_targets(page.locator("#messenger-input, #messenger-send, #messenger-tools"))
    difference = pixel_difference(page, before, composer.screenshot(animations="disabled"))
    request.node.user_properties.append(("changed_pixel_fraction", difference))
    assert difference < 0.01


def test_legacy_messenger_history_and_local_paging(page, origin):
    page.goto(origin + "/guide")
    key = "echobot.performance.sessionSync"
    previous = page.evaluate("key => localStorage.getItem(key)", key)
    calls = []
    try:
        page.evaluate("key => localStorage.setItem(key, 'off')", key)
        page.on("request", lambda req: calls.append(urlsplit(req.url).path))
        page.goto(origin + "/messenger?session_name=ci-dialogue")
        rows = page.locator("#messenger-messages .message-bubble")
        expect(rows).to_have_count(60)
        page.locator("#messenger-load-older").click()
        expect(rows).to_have_count(120)
        assert "/api/sessions/ci-dialogue" in calls
        assert "/api/sessions/ci-dialogue/history" not in calls
        assert "/api/sessions/ci-dialogue/sync" not in calls
    finally:
        page.evaluate("""([key, old]) => old === null
            ? localStorage.removeItem(key) : localStorage.setItem(key, old)""", [key, previous])
