const url = "/api/admin/local-models";

// This card never edits a saved profile, its credentials or the active model.
export function initLocalModels({ requestJson, t }) {
    const el = name => document.getElementById("local-" + name);
    const select = el("model");
    let catalog;
    let busy = false;
    let status = "hint";
    let result;
    const current = () => catalog?.models.find(item => item.id === select.value);

    function render() {
        const row = current();
        const queue = catalog?.queue;
        el("status").textContent = t(`local.${status}`, {
            count: catalog?.models.length, ms: catalog?.latency_ms,
            active: queue?.active, capacity: queue?.capacity, waiting: queue?.waiting,
            rejected: queue?.rejected,
        });
        el("controls").hidden = !row;
        el("refresh").disabled = select.disabled = el("copy").disabled = el("info").disabled = busy;
        el("probe").disabled = busy || !row?.allowed;
        el("info").hidden = !catalog?.ollama;
        el("result").textContent = result ? t(`local.${result.key}`, result.values || {}) : "";
        if (!row) return;
        el("details").textContent = [
            t("local.features", {list: row.capabilities?.join(", ") || t("admin.unknown")}),
            t("local.context", {count: row.context_length || t("admin.unknown")}),
            row.fallback ? t("local.fallback", {model: row.fallback}) : t("local.noFallback"),
            row.allowed ? t("local.allowed") : t("local.denied"),
        ].join(" · ");
    }

    async function load() {
        if (busy) return;
        busy = true;
        status = "loading";
        result = null;
        render();
        try {
            const previous = select.value;
            catalog = await requestJson(url, {cache:"no-store"});
            select.replaceChildren(...catalog.models.map(item => new Option(item.id, item.id)));
            if (catalog.models.some(item => item.id === previous)) select.value = previous;
            status = catalog.state;
        } catch {
            catalog = null;
            status = "unavailable";
        } finally {
            busy = false;
            render();
        }
    }

    async function run(action) {
        const row = current();
        if (busy || !row) return;
        if (action === "probe" && (!row.allowed || !window.confirm(t("local.confirm", {model:row.id})))) return;
        busy = true;
        result = {key:"loading"};
        render();
        try {
            if (action === "copy") {
                await navigator.clipboard.writeText(row.id);
                result = {key:"copied"};
            } else {
                const data = await requestJson(url + "/" + action, {
                    method:"POST", body:JSON.stringify({model:row.id}),
                });
                if (action === "capabilities") {
                    Object.assign(row, data);
                    result = null;
                } else {
                    result = {key:"measured", values:data};
                }
            }
        } catch (error) {
            result = {key:action === "copy" ? "copyError" : error.status === 429 ? "busy" : "failed"};
        } finally {
            busy = false;
            render();
        }
    }
    el("refresh").addEventListener("click", load);
    select.addEventListener("change", () => { result = null; render(); });
    el("probe").addEventListener("click", () => run("probe"));
    el("info").addEventListener("click", () => run("capabilities"));
    el("copy").addEventListener("click", () => run("copy"));
    return { refreshLanguage:render };
}
