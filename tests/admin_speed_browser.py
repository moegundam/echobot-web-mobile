from playwright.sync_api import expect


def test_admin_find_composition_deduplication_and_retry(page, origin):
    calls = []

    def search(route):
        calls.append(route.request.url)
        if len(calls) == 1:
            route.fulfill(status=503, json={})
        else:
            route.fulfill(json={"items": [{"name": "測試", "id": "test", "type": "session"}]})

    page.route("**/api/admin/search?*", search)
    page.goto(origin + "/admin")
    expect(page.locator("#overview-recent article").first).to_be_visible()
    field = page.locator("#admin-find")
    field.focus()
    field.dispatch_event("compositionstart")
    field.fill("測")
    # Hold the composition open past the debounce deadline.
    page.wait_for_timeout(350)
    assert not calls
    field.fill("測試")
    field.dispatch_event("compositionend")
    field.dispatch_event("input")
    retry = page.locator("#admin-matches button")
    expect(retry).to_be_visible()
    assert len(calls) == 1
    retry.focus()
    retry.press("Enter")
    expect(field).to_be_focused()
    expect(page.locator("#admin-matches a")).to_have_text("場次管理測試")
    field.fill("測試 ")
    expect(page.locator("#admin-matches a")).to_be_visible()
    expect(field).to_have_attribute("aria-busy", "false")
    assert len(calls) == 2
    field.press("ArrowDown")
    expect(page.locator("#admin-matches a")).to_be_focused()
    page.keyboard.press("Escape")
    expect(field).to_be_focused()
    expect(page.locator("#admin-matches")).to_be_hidden()


def test_model_monitor_recovers_from_unavailable_metrics(page, origin):
    page.route("**/api/admin/local-models/metrics", lambda route: route.fulfill(status=503, json={}))
    page.goto(origin + "/admin/models")
    page.locator("#model-monitor summary").click()
    summary = page.locator("#metrics-summary")
    expect(summary).to_contain_text("無法載入")
    page.unroute("**/api/admin/local-models/metrics")
    page.locator("#metrics-refresh").click()
    expect(page.locator("#metrics-body tr")).to_have_count(4)
    expect(summary).not_to_contain_text("無法載入")
    expect(summary).to_have_attribute("aria-busy", "false")
    first_row = page.locator("#metrics-body tr").first.element_handle()
    page.locator("#budget-window").fill("4096")
    assert first_row.evaluate("row => row.isConnected")


def test_stage_coalesces_simultaneous_focus_and_visibility(page, origin):
    # Wait until the initial context read has completed and listeners are active.
    page.add_init_script("""{
        const interval = window.setInterval;
        window.setInterval = (fn, ms, ...args) => {
            if (ms === 60000) window.stageTimerReady = true;
            return interval(fn, ms, ...args);
        };
    }""")
    page.goto(origin + "/stage?session_name=ci-dialogue")
    page.wait_for_function("window.stageTimerReady === true")
    expect(page.locator("#stage-session-select")).to_have_value("ci-dialogue")
    page.evaluate("""() => {
        const get = window.fetch;
        window.contextReads = 0;
        window.fetch = (url, ...args) => {
            if (String(url).endsWith('/runtime-context')) window.contextReads++;
            return get(url, ...args);
        };
        document.dispatchEvent(new Event('visibilitychange'));
        window.dispatchEvent(new Event('focus'));
    }""")
    reads = page.evaluate("window.contextReads")
    assert reads == 1, reads
