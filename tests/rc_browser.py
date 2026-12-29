"""Release-candidate UI states against an isolated service and synthetic replies."""
import pytest
from playwright.sync_api import expect


def _leaves_without_prompt(page):
    return page.evaluate("window.dispatchEvent(new Event('beforeunload', {cancelable: true}))")


def test_rc_home_review_retry_preserves_context_and_focus(page, origin):
    data = {
        "setup": {"step": "model"}, "recent": [], "profile": {"model": "", "voice": ""},
        "pending_memory": None, "pending_tools": None,
        "review_state": {"memory": "disabled", "tools": "unavailable"},
    }
    page.route("**/api/admin/overview", lambda route: route.fulfill(json=data))
    page.goto(origin + "/admin")
    memory, tools = page.locator("#overview-memory"), page.locator("#overview-tools")
    expect(memory).to_have_text("尚未啟用")
    expect(tools).to_have_text("暫時無法取得")
    retry = page.locator("#overview-retry")
    expect(retry).to_have_accessible_name("重新整理待審核項目")
    data.update(pending_memory=0, pending_tools=7, review_state={"memory": "ready", "tools": "ready"})
    retry.press("Enter")
    expect(retry).to_be_hidden()
    expect(memory).to_have_text("全部處理完成")
    expect(tools).to_have_text("7")
    expect(page.locator('.work-counts [href="#review-tools"]')).to_be_focused()
    expect(page.locator("#setup-primary")).to_have_attribute("href", "/admin/models?setup=1")
    page.route("**/api/admin/overview", lambda route: route.fulfill(status=403, json={}))
    page.reload()
    expect(memory).to_have_text("權限不足")
    expect(tools).to_have_text("權限不足")
    expect(retry).to_be_hidden()


def test_rc_draft_prompt_and_interrupted_reply_never_resubmit(page, origin):
    posts = []

    def partial(route):
        posts.append(route.request.method)
        route.fulfill(body='{"type":"chunk","delta":"Partial reply"}\n', content_type="application/x-ndjson")

    page.route("**/api/chat/stream", partial)
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    expect(page.locator("#messenger-session-select")).to_have_value("ci-dialogue")
    field = page.locator("#messenger-input")
    assert _leaves_without_prompt(page)
    field.fill("尚未送出的第一行\nsecond line")
    assert not _leaves_without_prompt(page)
    assert page.evaluate("!JSON.stringify([localStorage, sessionStorage]).includes('second line')")
    page.locator("#messenger-send").click()
    reply = page.locator("#messenger-messages .message-bubble").last
    expect(reply).to_contain_text("Partial reply")
    expect(reply).to_contain_text("請先查看對話紀錄")
    expect(page.locator("#messenger-status")).to_have_text("傳送結果未確認")
    assert _leaves_without_prompt(page)
    page.evaluate("window.dispatchEvent(new Event('online'))")
    expect(field).to_have_value("")
    assert posts == ["POST"]


def test_rc_model_save_is_distinct_from_verified_connection(page, origin):
    requests = []
    saved = {"id": "a", "provider": "demo", "model": "", "name": "Test"}

    def models(route):
        if route.request.method == "GET":
            route.fulfill(json={"active_model_id": "a", "models": [saved]})
            return
        requests.append(route.request.method)
        if route.request.url.endswith("/smoke"):
            route.fulfill(json={"ok": True, "model": "synthetic"})
        else:
            saved.update(route.request.post_data_json)
            route.fulfill(json=saved)
    page.route("**/api/llm-models**", models)
    page.goto(origin + "/admin/models?setup=1")
    field = page.locator("#model-chat-model")
    status = page.locator("#model-profile-status")
    expect(field).to_be_enabled()
    field.fill("")
    page.locator("#model-profile-smoke").click()
    expect(field).to_be_focused()
    expect(status).to_contain_text("請填寫模型名稱")
    assert not requests
    field.fill("synthetic")
    assert not _leaves_without_prompt(page)
    page.locator("#model-profile-save").click()
    expect(status).to_contain_text("已儲存")
    expect(status).to_contain_text("尚未測試連線")
    assert _leaves_without_prompt(page)
    assert requests == ["PATCH"]
    expect(field).to_have_value("synthetic")
    page.locator("#model-profile-smoke").click()
    expect(status).to_have_text("連線正常：synthetic")
    assert requests == ["PATCH", "POST"]


@pytest.mark.parametrize("scheme", ("light", "dark"))
def test_rc_theme_reflow_and_keyboard(page, origin, scheme):
    page.emulate_media(color_scheme=scheme)
    page.set_viewport_size({"width": 320, "height": 450})
    long_name = "設計助理" * 9 + "LongEnglishName" * 3
    item = dict(name=long_name, role_name="研究員", message_count=2)
    data = {
        "recent": [item], "setup": {"step": "resume", "session": item},
        "profile": {"model": "model-" * 12, "voice": ""},
        "pending_memory": 500, "pending_tools": 0,
    }
    page.route("**/api/admin/overview", lambda route: route.fulfill(json=data))
    page.goto(origin + "/admin")
    expect(page.locator("#overview-memory")).to_have_text("500+")
    expect(page.locator("#setup-primary")).to_have_accessible_name("繼續對話")
    page.locator("#setup-primary").focus()
    expect(page.locator("#setup-primary")).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert page.evaluate(r"""dark => {
        const panel = document.querySelector('.work-counts');
        const rgb = key => getComputedStyle(panel)[key].match(/\d+/g).slice(0,3).map(Number);
        return dark ? Math.max(...rgb('backgroundColor')) < 90 && Math.min(...rgb('color')) > 160
                    : Math.min(...rgb('backgroundColor')) > 200 && Math.max(...rgb('color')) < 100;
    }""", scheme == "dark")
    page.goto(origin + "/messenger?session_name=ci-dialogue")
    field = page.locator("#messenger-input")
    field.fill("多行文字\nLong words " * 8)
    # Resize the visual workspace as a soft keyboard or a rotation would.
    for width, height in ((390, 430), (844, 320), (390, 844)):
        page.set_viewport_size({"width": width, "height": height})
        field.focus()
        field.scroll_into_view_if_needed()
        expect(field).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    field.fill("")


def test_rc_pending_load_and_session_draft_leave(page, origin):
    page.add_init_script("""(() => {
        const fetch = window.fetch.bind(window);
        window.fetch = (url, options) => {
            if (!String(url).includes('/api/admin/overview')) return fetch(url, options);
            return new Promise(resolve => { window.resumeOverview = () => resolve(fetch(url, options)); });
        };
    })()""")
    page.goto(origin + "/admin")
    expect(page.locator("#overview-memory")).to_have_text("載入中")
    expect(page.locator("#overview-tools")).to_have_text("載入中")
    page.evaluate("window.resumeOverview()")
    expect(page.locator("#overview-recent")).to_contain_text("ci-dialogue")
    page.goto(origin + "/admin/sessions#new")
    field = page.locator("#sessions-create-name")
    assert _leaves_without_prompt(page)
    field.fill("rc-session-draft")
    assert not _leaves_without_prompt(page)
    page.locator("#sessions-new").click()
    page.locator("#sessions-new").click()
    expect(field).to_have_value("rc-session-draft")
    page.route("**/api/sessions", lambda route: route.fulfill(json={"name": "rc-session-draft"}))
    page.locator("#sessions-create").click()
    expect(field).to_have_value("")
    assert _leaves_without_prompt(page)


def test_rc_twofold_reflow_on_every_page(browser_context, origin):
    """Emulate the CSS viewport and pixel density of a 1280x900 display at 200%."""
    from scripts.browser_smoke import DEFAULT_PAGES, Viewport, _check_page

    context = browser_context.browser.new_context(
        locale="zh-TW", color_scheme="dark", service_workers="block",
        viewport={"width": 640, "height": 450}, device_scale_factor=2,
    )
    blocked = []

    def local_only(route):
        if route.request.url.startswith(origin + "/"):
            route.continue_()
        else:
            blocked.append(route.request.resource_type)
            route.abort()

    try:
        context.route("**/*", local_only)
        context.add_init_script("""
            localStorage.setItem('echobot.stage.renderMode', 'text');
            localStorage.setItem('echobot.shell.language', 'zh-Hant');
        """)
        for path in DEFAULT_PAGES:
            failures = _check_page(
                context, base_url=origin, page_path=path, viewport=Viewport(640, 450), screenshot_dir=None,
            )
            assert not failures, failures
        assert not blocked
    finally:
        context.close()
