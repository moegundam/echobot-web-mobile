const types = {
    "#review-memory": { key: "review.pendingMemory", url: "/api/memory/entries?review_status=pending&limit=100" },
    "#review-accepted": { key: "review.accepted", url: "/api/memory/entries?review_status=accepted&limit=100", readOnly: true },
    "#review-tools": { key: "overview.tools", url: "/api/tool-approvals?status=pending&limit=100" },
};

function node(tag, text = "") {
    const item = document.createElement(tag);
    item.textContent = text;
    return item;
}

export function initReviewCenter({ request, t, onDecision }) {
    const root = document.getElementById("review-center");
    let generation = 0;
    let busy = false;
    let snapshot;
    let returnTo;

    function categories() {
        const nav = node("nav");
        nav.setAttribute("aria-label", t("review.heading"));
        for (const [hash, kind] of Object.entries(types)) {
            const link = node("a", t(kind.key));
            link.href = hash;
            if (location.hash === hash) link.setAttribute("aria-current", "page");
            nav.append(link);
        }
        return nav;
    }

    function render() {
        const kind = types[location.hash];
        root.hidden = !kind;
        root.replaceChildren();
        if (!kind) return;
        const heading = node("h2", t("review.heading"));
        const back = node("a", t("review.back"));
        back.href = "#admin-root";
        const retry = node("button", t("admin.healthRefresh"));
        retry.type = "button";
        retry.disabled = busy;
        retry.addEventListener("click", () => refresh());
        const header = node("header");
        header.append(heading, retry, back);
        root.append(header, categories());
        const status = node("p");
        status.setAttribute("role", "status");
        root.append(status);
        if (!snapshot || snapshot.kind !== kind || snapshot.error) {
            status.textContent = t(snapshot?.error || "review.loading");
            return;
        }
        const notes = [];
        if (snapshot.recorded) notes.push(t("review.recorded"));
        if (!snapshot.items.length) notes.push(t(kind.readOnly ? "review.noAccepted" : "review.empty"));
        else if (kind.readOnly) notes.push(t("review.readOnly"));
        status.textContent = notes.join(" ");
        for (const item of snapshot.items) root.append(row(item));
    }

    async function refresh(recorded = false) {
        const token = ++generation;
        const kind = types[location.hash];
        snapshot = null;
        render();
        if (!kind) {
            if (location.hash === "#admin-root") returnTo?.focus({ preventScroll: true });
            return;
        }
        const memory = kind !== types["#review-tools"];
        const hash = memory ? "#review-memory" : "#review-tools";
        returnTo = document.querySelector(`.work-counts [href="${hash}"]`);
        try {
            const data = await request(kind.url, { cache: "no-store" });
            if (token !== generation) return;
            const entries = memory ? data.entries : data.approvals;
            const expected = kind.readOnly ? "accepted" : "pending";
            snapshot = { kind, memory, recorded, items: entries.filter(item =>
                (memory ? item.review_status : item.status) === expected) };
        } catch (error) {
            if (token !== generation) return;
            snapshot = { kind, error: [401, 403].includes(error.status) ? "review.denied" : "review.error" };
        }
        render();
        root.focus({ preventScroll: true });
        root.scrollIntoView({ block: "start" });
    }

    function row(item) {
        const { memory } = snapshot;
        const token = generation;
        const id = memory ? item.memory_id : item.approval_id;
        const title = memory ? item.source_kind : item.tool_name;
        const details = node("details");
        const detail = memory ? item.content : [
            item.session_name, item.required_actor_role, item.job_id,
            item.expires_at && t("review.expires") + " · " + item.expires_at,
        ].filter(Boolean).join("\n");
        details.append(node("summary", t("review.details")), node("pre", detail));
        const article = node("article");
        article.className = "review-center-item";
        const scope = memory ? [item.scope_kind, item.scope_key] : [item.session_name];
        article.append(node("strong", [title, ...scope].filter(Boolean).join(" · ")), details);
        if (snapshot.kind.readOnly) return article;
        const actions = node("div");
        actions.className = "review-center-actions";
        for (const action of ["accept", "reject"]) {
            const button = node("button", t(action === "accept" ? "review.accept" : "review.reject"));
            button.type = "button";
            button.disabled = busy || !id || (memory && (!Number.isInteger(item.revision) || item.revision < 1));
            button.addEventListener("click", async () => {
                if (busy || token !== generation || !window.confirm(
                    [t("review.confirm"), t(action === "accept" ? "review.accept" : "review.reject"), title, ...scope].filter(Boolean).join(" · "),
                )) return;
                busy = true;
                root.querySelectorAll("button").forEach(control => { control.disabled = true; });
                const encoded = encodeURIComponent(id);
                const url = memory ? "/api/memory/entries/" + encoded
                    : "/api/tool-approvals/" + encoded + (action === "accept" ? "/approve" : "/reject");
                try {
                    await request(url, {
                        method: memory ? "PATCH" : "POST",
                        body: JSON.stringify(memory ? { action, expected_revision: item.revision } : {}),
                    });
                    busy = false;
                    onDecision?.();
                    if (token === generation) await refresh(true);
                    else render();
                } catch {
                    busy = false;
                    render();
                    const message = root.querySelector("[role=status]");
                    if (message && token === generation) message.textContent = t("review.failed");
                }
            });
            actions.append(button);
        }
        article.append(actions);
        return article;
    }
    window.addEventListener("hashchange", () => refresh());
    void refresh();
    return { refresh, render };
}
