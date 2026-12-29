"""Ensure a page restored from navigation does not accumulate requests."""
from playwright.sync_api import expect


def test_page_exit_cancels_queries_and_restores_once(page, origin):
    page.goto(origin + "/admin/sessions")
    listing = page.locator("#sessions-list")
    expect(listing).to_contain_text("ci-dialogue")
    expect(listing).to_have_attribute("aria-busy", "false")
    page.evaluate("""() => {
        window.calls = 0;
        const original = window.fetch;
        window.fetch = (url, init) => {
            if (!String(url).includes("/api/admin/sessions")) return original(url, init);
            window.calls++;
            if (window.calls % 2 === 0) return original(url, init);
            window.signal = init.signal;
            return new Promise((resolve, reject) => {
                init.signal.addEventListener("abort", () => reject(init.signal.reason), {once: true});
            });
        };
    }""")
    for n in range(3):
        page.locator("#sessions-search").fill("ci-dia" + "logue"[:n])
        page.wait_for_function("n => window.calls === n", arg=2 * n + 1)
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
        assert page.evaluate("window.signal.aborted")
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        expect(listing).to_have_attribute("aria-busy", "false")
        expect(listing).to_contain_text("ci-dialogue")
        assert page.evaluate("window.calls") == 2 * (n + 1)
