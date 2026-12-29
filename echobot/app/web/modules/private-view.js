/** A page hint detects account changes. Only the server authenticates a user. */
const view = globalThis.document?.querySelector?.('meta[name="echobot-view"]')?.content;
let closing = false;
let curtain;
let lastCheck = 0;

export function hasPrivateView() {
    return Boolean(view);
}

function closePrivateView() {
    if (closing) return;
    closing = true;
    // Clear detached form values and stale query parameters before a fresh navigation.
    document.documentElement.dataset.accountChanged = "true";
    document.body.replaceChildren();
    window.location.replace(window.location.pathname);
}

export async function viewFetch(url, options = {}) {
    if (!view) return fetch(url, options);
    if (closing) throw new Error("Account changed");
    const target = new URL(url, location.href);
    if (target.origin !== location.origin || !target.pathname.startsWith("/api/")) {
        return fetch(url, options);
    }
    const headers = new Headers(options.headers);
    headers.set("X-EchoBot-View", view);
    const response = await fetch(url, {...options, headers, mode: "same-origin", cache: "no-store"});
    if (response.headers.get("X-EchoBot-View-Changed") === "1") {
        closePrivateView();
        throw new Error("Account changed");
    }
    return response;
}

function protectPage() {
    lastCheck += 1;
    if (curtain || closing) return;
    document.body.style.setProperty("display", "none", "important");
    document.body.inert = true;
    curtain = document.createElement("div");
    curtain.id = "private-view-check";
    curtain.setAttribute("role", "status");
    const retry = document.createElement("button");
    retry.type = "button";
    const locale = document.documentElement.lang;
    retry.textContent = /^zh-(CN|Hans|SG)/i.test(locale)
        ? "重新确认账号" : /^zh/i.test(locale) ? "重新確認帳號" : "Check account again";
    retry.addEventListener("click", verifyView);
    curtain.append(retry);
    document.documentElement.append(curtain);
}

async function verifyView() {
    if (!curtain || closing || document.hidden) return;
    const check = ++lastCheck;
    try {
        const response = await viewFetch("/api/access");
        if (!response.ok || document.hidden || closing) return;
        const access = await response.json();
        if (check !== lastCheck || !access.role || document.hidden || closing) return;
        curtain.remove();
        curtain = null;
        document.body.style.removeProperty("display");
        document.body.inert = false;
    } catch {
        // A network failure proves nothing about the account. Keep the page
        // private until the same owner reconnects, with no persisted draft.

    }
}

if (view) {
    document.addEventListener("visibilitychange", () => {
        if (document.hidden) protectPage();
        else void verifyView();
    });
    window.addEventListener("pagehide", event => {
        if (event.persisted) protectPage();
    });
    window.addEventListener("pageshow", event => {
        if (event.persisted) {
            protectPage();
            void verifyView();
        }
    });
    window.addEventListener("online", verifyView);
}
