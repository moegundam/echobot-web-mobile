const reviewLabels = {
    disabled: "overview.disabled", loading: "overview.loading", complete: "overview.complete",
    denied: "overview.denied", failed: "overview.failed",
};

export function overviewController(request, t) {
    let snapshot;
    let generation = 0;
    const setup = setupPanel(t, () => load());
    const byId = id => document.getElementById("overview-" + id);
    const retry = byId("retry");
    let loading = true;
    let denied = false;
    retry.addEventListener("click", async () => {
        const first = ["memory", "tools"].find(key => byId(key).dataset.state === "failed");
        await load();
        if (!retry.hidden) retry.focus();
        else if (first) byId(first).previousElementSibling.querySelector("a").focus();
    });
    function renderCounts() {
        let failed = false;
        for (const key of ["memory", "tools"]) {
            const value = snapshot?.["pending_" + key];
            let state = "failed";
            if (loading) state = "loading";
            else if (denied) state = "denied";
            else if (Number.isInteger(value) && value >= 0) state = value ? "pending" : "complete";
            else if (snapshot?.review_state?.[key] === "disabled") state = "disabled";
            failed ||= state === "failed";
            byId(key).dataset.state = state;
            byId(key).textContent = state === "pending"
                ? value + (key === "memory" && value === 500 ? "+" : "") : t(reviewLabels[state]);
        }
        retry.disabled = loading;
        if (!loading) retry.hidden = !failed;
        retry.textContent = t("overview.refresh");
        retry.setAttribute("aria-label", t("overview.refreshReviews"));
    }
    function render() {
        setup(snapshot);
        renderCounts();
        const unavailable = t(denied ? "overview.denied" : loading ? "overview.loading" : "overview.failed");
        for (const field of ["model", "voice"]) {
            byId(field).textContent = snapshot?.profile
                ? (snapshot.profile[field] || t("runtimeContext.notSet")) : unavailable;
        }
        const list = byId("recent");
        list.replaceChildren();
        const recent = snapshot?.recent;
        if (!recent?.length) {
            list.textContent = recent ? t("sessions.empty") : unavailable;
            return;
        }
        for (const item of recent) {
            const row = document.createElement("article");
            const name = document.createElement("strong");
            name.textContent = item.name;
            const meta = document.createElement("span");
            meta.textContent = item.role_name + " · " + t("sessions.messageCount", {count:item.message_count});
            row.append(name, meta);
            for (const [route, key] of [["messenger", "guide.openMessenger"], ["stage", "guide.openStage"]]) {
                const link = document.createElement("a");
                link.href = "/" + route + "?session_name=" + encodeURIComponent(item.name);
                link.textContent = t(key);
                link.setAttribute("aria-label", t(key) + " · " + item.name);
                row.append(link);
            }
            list.append(row);
        }
    }
    async function load() {
        const current = ++generation;
        loading = true;
        renderCounts();
        let next, forbidden = false;
        try {
            next = await request("/api/admin/overview", {cache: "no-store"});
        } catch (error) {
            forbidden = [401, 403].includes(error.status);
            next = null;
        }
        if (current !== generation) return;
        denied = forbidden;
        loading = false;
        snapshot = next;
        render();
    }
    return {load,render};
}

const steps = ["setup.model", "setup.character", "setup.session", "setup.chat"];
const paths = [
    "/admin/models?setup=1",
    "/admin/characters?setup=1",
    "/admin/sessions?setup=1#new",
];

function setupPanel(t, reload) {
    const field = id => document.getElementById("setup-" + id);
    const entry = field("entry");
    const action = field("primary");
    const retry = field("retry");
    const skip = field("skip");
    const reopen = field("reopen");
    const track = field("track");
    let dismissed = false;
    function toggle(hide) {
        dismissed = hide;
        entry.hidden = hide;
        reopen.hidden = !hide;
        (hide ? reopen : action).focus();
    }
    skip.addEventListener("click", () => toggle(true));
    reopen.addEventListener("click", () => toggle(false));
    retry.addEventListener("click", async () => {
        retry.disabled = true;
        entry.setAttribute("aria-busy", "true");
        await reload();
        retry.disabled = false;
        if (!action.hidden) action.focus();
    });
    return snapshot => {
        if (snapshot === undefined) return;
        entry.setAttribute("aria-busy", "false");
        const state = snapshot?.setup;
        const index = steps.indexOf(`setup.${state?.step}`);
        const session = state?.session;
        const resume = state?.step === "resume" && Boolean(session?.name);
        const guided = index >= 0 && (index !== 3 || Boolean(session?.name));
        const ready = resume || guided;
        entry.hidden = guided && dismissed;
        reopen.hidden = !entry.hidden;
        entry.dataset.view = resume ? "resume" : guided ? "guide" : "unavailable";
        field("title").removeAttribute("data-i18n-key");
        field("title").textContent = resume ? session.name : t(guided ? "setup.start" : "setup.unavailable");
        field("caption").hidden = field("note").hidden = !ready;
        field("caption").textContent = resume ? t("setup.latest") : t("setup.progress", {n: index + 1});
        field("note").textContent = resume
            ? session.role_name + " · " + t("sessions.messageCount", {count: session.message_count})
            : t("setup.help");
        retry.hidden = ready;
        action.hidden = !ready;
        action.removeAttribute("href");
        skip.hidden = track.hidden = !guided;
        track.replaceChildren();
        if (!ready) return;
        action.textContent = t(resume ? "setup.resume" : steps[index]);
        action.setAttribute("aria-label", action.textContent);
        if (resume || index === 3) {
            const query = resume ? "?" : "?setup=1&";
            action.href = "/messenger" + query + "session_name=" + encodeURIComponent(session.name);
        } else {
            action.href = paths[index];
        }
        if (!guided) return;
        steps.forEach((step, position) => {
            const item = document.createElement("li");
            if (position === index) item.setAttribute("aria-current", "step");
            item.dataset.status = position < index ? "done" : position === index ? "current" : "pending";
            const number = document.createElement("span");
            number.textContent = position < index ? "✓" : String(position + 1);
            item.append(number, t(step));
            track.append(item);
        });
    };
}
