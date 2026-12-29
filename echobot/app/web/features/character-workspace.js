/** Tab selection never submits the form. Manual snapshots restore to the dirty draft only. */
export function initCharacterWorkspace({ editor, selected, state, t, request, guard }) {
    const byId = id => document.getElementById(id);
    const tabs = Array.from(byId("character-tabs").querySelectorAll("button"));
    const message = byId("trial-message");
    const trial = byId("trial-run");
    const reply = byId("trial-result");
    const versions = byId("version-select");
    const save = byId("version-save");
    const load = byId("version-load");
    const status = byId("version-result");
    let current = 1;
    // null means the first profile is still loading, "" is an unsaved profile.
    let owner = null;
    let generation = 0;
    let versionRequest = 0;
    let trialRequest;

    function show(index, focus = false) {
        current = index;
        tabs.forEach((tab, i) => {
            tab.tabIndex = i === current ? 0 : -1;
            tab.setAttribute("aria-selected", String(i === current));
            byId(tab.getAttribute("aria-controls")).hidden = i !== current;
        });
        if (focus) tabs[index].focus();
        if (index === 4) void refreshVersions();
    }

    tabs.forEach((tab, index) => {
        tab.addEventListener("click", () => show(index));
        tab.addEventListener("keydown", event => {
            const next = {
                ArrowRight: (index + 1) % tabs.length,
                ArrowLeft: (index + tabs.length - 1) % tabs.length,
                Home: 0, End: tabs.length - 1,
            }[event.key];
            if (next === undefined) return;
            event.preventDefault();
            show(next, true);
        });
    });

    for (const control of [message, versions]) {
        for (const event of ["input", "change"]) {
            control.addEventListener(event, e => e.stopPropagation());
        }
    }
    function url() {
        return "/api/character-profiles/" + encodeURIComponent(owner) + "/versions";
    }
    function versionBusy(busy) {
        versions.disabled = busy || !versions.value;
        save.disabled = busy || !owner || state.busy;
        load.disabled = busy || !versions.value || state.busy;
    }
    async function refreshVersions(snapshot = false) {
        const token = ++versionRequest;
        versions.replaceChildren();
        status.textContent = "";
        versionBusy(true);
        if (!owner || state.busy) return;
        try {
            if (snapshot) await request(url(), { method: "POST", body: "{}" });
            if (token !== versionRequest) return;
            const result = await request(url(), { cache: "no-store" });
            if (token !== versionRequest) return;
            for (const item of result.versions) {
                const time = new Date(item.created_at).toLocaleString(document.documentElement.lang);
                versions.add(new Option(time + " · " + item.id.slice(-6), item.id));
            }
            if (!versions.length) status.textContent = t("editor.none");
            if (snapshot) status.textContent = t("editor.done");
        } catch {
            if (token === versionRequest) status.textContent = t("editor.failed");
        } finally {
            if (token === versionRequest) versionBusy(false);
        }
    }
    save.addEventListener("click", () => void refreshVersions(true));
    load.addEventListener("click", async () => {
        if (!versions.value || state.busy || !owner) return;
        const token = ++versionRequest;
        versionBusy(true);
        try {
            const version = await request(url() + "/" + encodeURIComponent(versions.value), { cache: "no-store" });
            if (token !== versionRequest || version.character.name !== owner || !guard.confirmDiscard()) return;
            clearTrial();
            editor.fill(version.character);
            status.textContent = t("editor.restored");
        } catch {
            if (token === versionRequest) status.textContent = t("editor.failed");
        } finally {
            if (token === versionRequest) versionBusy(false);
        }
    });
    function clearTrial() {
        generation++;
        trialRequest?.abort();
        reply.textContent = "";
        trial.disabled = state.busy;
    }
    message.addEventListener("input", clearTrial);
    byId("character-profile-form").addEventListener("input", clearTrial);
    window.addEventListener("pagehide", clearTrial);
    trial.addEventListener("click", async () => {
        const model = editor.trialModel();
        const prompt = editor.read().prompt;
        const text = message.value.trim();
        if (!model || !text || !prompt || prompt.length > 4096) {
            reply.textContent = t("editor.missing");
            return;
        }
        if (!window.confirm(t("editor.confirm", { model }))) return;
        const token = ++generation;
        trial.disabled = true;
        reply.textContent = t("local.loading");
        trialRequest = new AbortController();
        try {
            const data = await request("/api/admin/character-trial", {
                method: "POST", signal: trialRequest.signal,
                body: JSON.stringify({ model, prompt, message: text }),
            });
            if (token === generation) reply.textContent = data.reply;
        } catch (error) {
            if (token === generation) reply.textContent = t(error.status === 403 ? "local.denied" : "local.failed");
        } finally {
            if (token === generation) trial.disabled = false;
        }
    });
    function reset() {
        clearTrial();
        const waitingForProfile = !state.payload && !state.isCreating;
        message.disabled = waitingForProfile;
        if (waitingForProfile) {
            trial.disabled = true;
            versionBusy(true);
            return;
        }
        const name = state.isCreating ? "" : selected()?.name || "";
        if (name !== owner) {
            message.value = "";
            if (!name) show(0);
            else if (owner === "") show(1);
        }
        owner = name;
        versionRequest++;
        versions.replaceChildren();
        versionBusy(false);
        status.textContent = "";
        if (current === 4 && !state.busy) void refreshVersions();
    }
    show(current);
    return { reset };
}
