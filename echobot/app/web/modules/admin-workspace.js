import { initShellSessionLinks } from "../shell-session-links.js?v=site-public-6";

const SETUP_STEPS = Object.freeze({
    1: { label: "setup.model", next: "/admin/characters?setup=1" },
    2: { label: "setup.character", next: "/admin/sessions?setup=1#new" },
    3: { label: "setup.session", next: "" },
    4: { label: "setup.chat", next: "/admin", finish: true },
});

export function initSecondaryActionMenu(menu) {
    if (!menu) return;
    const summary = menu.querySelector("summary");
    menu.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || !menu.open) return;
        event.preventDefault();
        menu.open = false;
        summary?.focus();
    });
    document.addEventListener("pointerdown", (event) => {
        if (menu.open && !menu.contains(event.target)) menu.open = false;
    });
}

export function initSetupNavigation({ step, t, confirmDiscard, container, onSkip } = {}) {
    const config = SETUP_STEPS[step];
    if (!config || new URLSearchParams(location.search).get("setup") !== "1") {
        return null;
    }

    const navigation = document.createElement("nav");
    navigation.id = "setup-progress";
    navigation.className = "setup-progress";
    const back = document.createElement("a");
    back.className = "setup-progress-back";
    back.href = "/admin";
    const label = document.createElement("span");
    label.className = "setup-progress-label";
    const current = document.createElement("strong");
    current.className = "setup-progress-step";
    const hint = document.createElement("p");
    hint.className = "setup-progress-hint";
    const next = document.createElement("a");
    next.className = "setup-progress-next";
    const skip = document.createElement("button");
    skip.type = "button";
    skip.className = "setup-progress-skip";

    let confirmedSessionName = "";
    function refresh() {
        navigation.setAttribute("aria-label", t("setup.progress", { n: step }));
        back.textContent = t("setup.back");
        label.textContent = t("setup.progress", { n: step });
        current.textContent = t(config.label);
        skip.textContent = t("setup.skip");
        const destination = step === 3 && confirmedSessionName
            ? `/messenger?setup=1&session_name=${encodeURIComponent(confirmedSessionName)}`
            : config.next;
        next.href = destination || "#";
        next.textContent = t(config.finish ? "setup.finish" : "setup.next");
        const needsSession = step === 3 && !confirmedSessionName;
        next.hidden = needsSession;
        hint.hidden = !needsSession;
        hint.textContent = needsSession ? t("setup.pick") : "";
    }

    function allowNavigation(event) {
        if (typeof confirmDiscard === "function" && !confirmDiscard()) {
            event.preventDefault();
        }
    }

    [back, next].forEach((link) => link.addEventListener("click", allowNavigation));
    skip.addEventListener("click", () => {
        const url = new URL(location.href);
        url.searchParams.delete("setup");
        history.replaceState(null, "", `${url.pathname}${url.search}${url.hash}`);
        navigation.remove();
        onSkip?.();
    });
    if (!config.finish) navigation.append(back);
    navigation.append(label, current, hint, next, skip);
    (container || document.querySelector("main"))?.prepend(navigation);
    refresh();
    return {
        refresh,
        setSession(name) {
            confirmedSessionName = String(name || "").trim();
            refresh();
            if (confirmedSessionName) {
                next.focus();
            }
        },
    };
}

const destinations = [
    ["/admin", "work.home", "M3 10 12 3l9 7v11h-6v-7H9v7H3Z"],
    ["/messenger", "work.chat", "M4 4h16v13H9l-5 4ZM8 9h8m-8 4h5"],
    ["/admin/characters", "work.role", "M16 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21v-2c0-7 16-7 16 0v2"],
    ["/admin#review-memory", "work.memory", "M4 4h16v16H4ZM8 2v4m8-4v4M8 11h8m-8 4h5"],
    ["/admin/sessions", "admin.sessions", "M3 5h18M3 12h18M3 19h18"],
    ["/stage", "guide.openStage", "M2 4h20v13H2Zm10 13v4m-5 0h10"],
    ["/console", "admin.console", "M3 4h18v16H3Zm4 5 3 3-3 3m6 0h4"],
];

function addLabel(parent, tag, key) {
    const label = document.createElement(tag);
    label.dataset.i18nKey = key;
    parent.append(label);
    return label;
}

function addItem(parent, [href, key, path]) {
    const item = document.createElement(href ? "a" : "button");
    if (href) {
        item.href = href;
        if (href === location.pathname) item.setAttribute("aria-current", "page");
        if (href === "/messenger" || href === "/stage") item.dataset.sessionLink = "";
    } else {
        item.type = "button";
    }
    if (path) {
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        const icon = document.createElementNS(svg.namespaceURI, "path");
        icon.setAttribute("d", path);
        svg.setAttribute("viewBox", "0 0 24 24");
        svg.setAttribute("aria-hidden", "true");
        svg.append(icon);
        item.append(svg);
    }
    addLabel(item, "span", key);
    parent.append(item);
    return item;
}

function populate(nav, pages) {
    nav.dataset.i18nAriaLabelKey = "admin.navigation";
    addLabel(nav, "h2", "work.tasks");
    for (const i of [0, 4, 1, 2, 3, 5, 6]) addItem(nav, destinations[i]);
    for (const [key, routes] of [
        ["work.settings", ["models", "voice-models", "live2d", "channels", "openwebui"]],
        ["work.help", ["guide", "structure", "deployment"]],
    ]) {
        addLabel(nav, "h2", key);
        for (const route of routes) {
            const path = "/admin/" + route;
            addItem(nav, [path, pages[path][0]]);
        }
    }
}

export function initWorkspace(pages) {
    if (document.getElementById("admin-rail") || !document.querySelector(".admin-root")) return;
    const rail = document.createElement("nav");
    rail.id = "admin-rail";
    const brand = document.createElement("strong");
    brand.textContent = "EchoBot";
    rail.append(brand);
    populate(rail, pages);
    const bar = document.createElement("nav");
    bar.id = "admin-tabs";
    bar.dataset.i18nAriaLabelKey = "admin.navigation";
    destinations.slice(0, 4).forEach(item => addItem(bar, item));
    const more = addItem(bar, [null, "work.more", "M4 5h16M4 12h16M4 19h16"]);
    more.id = "admin-more";
    more.setAttribute("aria-haspopup", "dialog");
    more.setAttribute("aria-controls", "admin-menu");
    const menu = document.createElement("dialog");
    menu.id = "admin-menu";
    menu.dataset.i18nAriaLabelKey = "admin.navigation";
    const close = addItem(menu, [null, "work.close"]);
    const links = document.createElement("nav");
    populate(links, pages);
    menu.append(links);
    more.addEventListener("click", () => menu.showModal());
    close.addEventListener("click", () => menu.close());
    menu.addEventListener("click", event => {
        if (event.target === menu) menu.close();
    });
    window.matchMedia("(min-width: 1100px)").addEventListener?.("change", () => menu.close());
    document.body.prepend(rail);
    document.body.append(bar, menu);
    document.body.classList.add("with-workspace");
    initShellSessionLinks();
}
