const targets = {
    session: ["/messenger?session_name=", "admin.sessions"],
    character: ["/admin/characters?character=", "work.role"],
    model: ["/admin/models?profile=", "admin.llmModels"],
};

export function initAdminFind(request, t) {
    const input = document.getElementById("admin-find");
    const list = document.getElementById("admin-matches");
    let timer;
    let active;
    let result;
    let currentQuery = "";
    let composing = false;

    function hide() {
        clearTimeout(timer);
        active?.abort();
        active = null;
        currentQuery = "";
        result = null;
        input.setAttribute("aria-busy", "false");
        list.hidden = true;
        input.setAttribute("aria-expanded", "false");
        list.replaceChildren();
    }

    function render() {
        if (!result) return;
        list.replaceChildren();
        for (const item of result.items || []) {
            const target = targets[item.type];
            if (!target) continue;
            const link = document.createElement("a");
            const label = document.createElement("small");
            label.textContent = t(target[1]);
            link.href = target[0] + encodeURIComponent(item.id);
            link.append(label, document.createTextNode(item.name));
            list.append(link);
        }
        if (result.partial || !list.childElementCount) {
            const note = document.createElement("p");
            let message = result.partial ? "work.narrow" : "work.empty";
            if (result.failed) message = "work.findError";
            if (result.loading) message = "overview.loading";
            note.textContent = t(message);
            list.append(note);
            if (result.failed) {
                const retry = document.createElement("button");
                retry.type = "button";
                retry.textContent = t("work.retryFind");
                retry.addEventListener("click", () => {
                    input.focus();
                    search(true);
                });
                list.append(retry);
            }
        }
        list.hidden = false;
        input.setAttribute("aria-expanded", "true");
    }

    function search(immediate = false) {
        const query = input.value.trim();
        if (composing || (query === currentQuery && !immediate)) return;
        hide();
        currentQuery = query;
        if (!query) return;
        const controller = new AbortController();
        active = controller;
        timer = setTimeout(async () => {
            input.setAttribute("aria-busy", "true");
            result = { loading: true };
            render();
            try {
                const data = await request("/api/admin/search?q=" + encodeURIComponent(query), {
                    signal: controller.signal, cache: "no-store",
                });
                if (controller !== active) return;
                result = data;
            } catch {
                if (controller !== active) return;
                result = { failed: true };
            }
            input.setAttribute("aria-busy", "false");
            render();
        }, immediate ? 0 : 200);
    }

    input.addEventListener("compositionstart", () => {
        composing = true;
        hide();
    });
    input.addEventListener("compositionend", () => {
        composing = false;
        if (document.activeElement === input) search();
    });
    input.addEventListener("input", event => {
        if (!event.isComposing) search();
    });
    input.addEventListener("click", () => { if (list.hidden) search(); });
    const region = input.closest("search");
    region.addEventListener("keydown", event => {
        if (composing || event.isComposing) return;
        if (event.key === "Escape") {
            event.preventDefault();
            hide();
            input.focus();
        }
        if (event.key === "Enter" && event.target === input) {
            event.preventDefault();
            const link = list.querySelector("a");
            if (link) link.click();
            else if (!result?.loading) search(true);
        }
        if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
        const items = [input, ...list.querySelectorAll("a, button")];
        if (items.length < 2) return;
        event.preventDefault();
        const delta = event.key === "ArrowDown" ? 1 : -1;
        items[(items.indexOf(event.target) + delta + items.length) % items.length].focus();
    });
    region.addEventListener("focusout", event => {
        if (event.relatedTarget && !region.contains(event.relatedTarget)) hide();
    });
    document.addEventListener("pointerdown", event => {
        if (!region.contains(event.target)) hide();
    });
    return { render };
}
