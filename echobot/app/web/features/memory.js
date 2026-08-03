function element(id) {
    return document.getElementById(id);
}

export function createMemoryModule({
    getSessionName,
    requestJson,
    setRunStatus,
    t,
}) {
    let entries = [];
    let activeSessionName = "";
    let loading = false;
    let refreshGeneration = 0;

    function initialize() {
        const panel = element("console-memory-panel");
        const refreshButton = element("memory-refresh-button");
        const list = element("memory-entry-list");
        if (!panel || panel.dataset.bound === "true") {
            return;
        }
        panel.dataset.bound = "true";
        panel.addEventListener("toggle", () => {
            if (panel.open) {
                void refresh();
            }
        });
        refreshButton?.addEventListener("click", () => {
            void refresh();
        });
        list?.addEventListener("click", (event) => {
            const button = event.target.closest("button[data-memory-action]");
            if (!button) {
                return;
            }
            void handleAction(button);
        });
        render();
    }

    async function refresh(sessionName = getSessionName()) {
        const generation = ++refreshGeneration;
        const normalizedSession = String(sessionName || "").trim();
        activeSessionName = normalizedSession;
        if (!normalizedSession) {
            loading = false;
            setControlsBusy(false);
            render();
            return;
        }
        loading = true;
        renderStatus(t("console.memoryLoading"));
        setControlsBusy(true);
        try {
            const query = new URLSearchParams({
                scope_kind: "session",
                scope_key: normalizedSession,
                session_name: normalizedSession,
                limit: "200",
            });
            const payload = await requestJson(`/api/memory/entries?${query}`);
            if (!isCurrentRequest(generation, normalizedSession)) {
                return;
            }
            entries = Array.isArray(payload?.entries) ? payload.entries : [];
            loading = false;
            render();
        } catch (error) {
            if (!isCurrentRequest(generation, normalizedSession)) {
                return;
            }
            console.error(error);
            loading = false;
            renderStatus(error.message || t("console.memoryLoadFailed"), true);
        } finally {
            if (generation === refreshGeneration) {
                loading = false;
                setControlsBusy(false);
            }
        }
    }

    function afterSessionChange(sessionName) {
        refreshGeneration += 1;
        activeSessionName = String(sessionName || "").trim();
        entries = [];
        loading = false;
        setControlsBusy(false);
        render();
        if (element("console-memory-panel")?.open) {
            void refresh(activeSessionName);
        }
    }

    async function handleAction(button) {
        const memoryId = String(button.dataset.memoryId || "").trim();
        const action = String(button.dataset.memoryAction || "").trim();
        const revision = Number.parseInt(button.dataset.memoryRevision || "", 10);
        if (!memoryId || !action || !Number.isInteger(revision)) {
            return;
        }
        if (action === "delete" && !window.confirm(t("console.memoryDeleteConfirm"))) {
            return;
        }
        const sessionName = String(getSessionName() || activeSessionName || "").trim();
        button.disabled = true;
        renderStatus(t("console.memorySaving"));
        try {
            if (action === "delete") {
                const query = new URLSearchParams({session_name: sessionName});
                await requestJson(`/api/memory/entries/${encodeURIComponent(memoryId)}?${query}`, {
                    method: "DELETE",
                    body: JSON.stringify({expected_revision: revision}),
                });
            } else {
                const body = {
                    action: action === "expiry" ? "set_expiry" : action,
                    expected_revision: revision,
                };
                if (action === "expiry") {
                    const input = element(`memory-expiry-${memoryId}`);
                    if (!input?.value) {
                        throw new Error(t("console.memoryExpiryRequired"));
                    }
                    body.expires_at = new Date(input.value).toISOString();
                }
                const query = new URLSearchParams({ session_name: sessionName });
                await requestJson(`/api/memory/entries/${encodeURIComponent(memoryId)}?${query}`, {
                    method: "PATCH",
                    body: JSON.stringify(body),
                });
            }
            if (sessionName === String(getSessionName() || "").trim()) {
                setRunStatus(t("console.memorySaved"), "console.memorySaved");
                await refresh(sessionName);
            }
        } catch (error) {
            console.error(error);
            if (sessionName === String(getSessionName() || "").trim()) {
                renderStatus(error.message || t("console.memorySaveFailed"), true);
                setRunStatus(error.message || t("console.memorySaveFailed"));
            }
        } finally {
            button.disabled = false;
        }
    }

    function render() {
        const list = element("memory-entry-list");
        if (!list) {
            return;
        }
        list.replaceChildren();
        if (!activeSessionName) {
            renderStatus(t("console.memorySelectSession"));
            return;
        }
        if (entries.length === 0) {
            renderStatus(
                loading ? t("console.memoryLoading") : t("console.memoryEmpty"),
            );
            return;
        }
        const fragment = document.createDocumentFragment();
        for (const entry of entries) {
            fragment.append(createEntryRow(entry));
        }
        list.append(fragment);
        renderStatus(t("console.memoryCount", { count: entries.length }));
    }

    function createEntryRow(entry) {
        const row = document.createElement("article");
        row.className = "memory-entry-row";

        const header = document.createElement("div");
        header.className = "memory-entry-header";
        const statusBadge = document.createElement("span");
        statusBadge.className = `memory-status memory-status-${entry.review_status}`;
        statusBadge.textContent = t(`console.memoryStatus.${entry.review_status}`);
        const provenance = document.createElement("span");
        provenance.className = "muted-text memory-provenance";
        provenance.textContent = t("console.memoryProvenance", {
            source: entry.source_kind,
            character: entry.source_character_name || t("console.memoryNoCharacter"),
        });
        header.append(statusBadge, provenance);

        const content = document.createElement("p");
        content.className = "memory-entry-content";
        content.textContent = entry.content;

        const controls = document.createElement("div");
        controls.className = "memory-entry-controls";
        const expiryLabel = document.createElement("label");
        expiryLabel.className = "memory-expiry-field";
        const expiryText = document.createElement("span");
        expiryText.textContent = t("console.memoryExpiry");
        const expiryInput = document.createElement("input");
        expiryInput.id = `memory-expiry-${entry.memory_id}`;
        expiryInput.type = "datetime-local";
        expiryInput.value = localDateTimeValue(entry.expires_at);
        expiryLabel.append(expiryText, expiryInput);
        controls.append(expiryLabel);
        controls.append(actionButton("expiry", entry, "console.memorySetExpiry"));
        if (entry.review_status === "pending") {
            controls.append(actionButton("accept", entry, "console.memoryAccept", true));
            controls.append(actionButton("reject", entry, "console.memoryReject"));
        }
        controls.append(actionButton("delete", entry, "console.memoryDelete"));

        row.append(header, content, controls);
        return row;
    }

    function actionButton(action, entry, key, primary = false) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = primary
            ? "primary-button ghost-button-compact"
            : "ghost-button ghost-button-compact";
        button.dataset.memoryAction = action;
        button.dataset.memoryId = entry.memory_id;
        button.dataset.memoryRevision = String(entry.revision);
        button.textContent = t(key);
        return button;
    }

    function renderStatus(message, isError = false) {
        const status = element("memory-panel-status");
        if (!status) {
            return;
        }
        status.textContent = message;
        status.classList.toggle("is-error", isError);
    }

    function setControlsBusy(isBusy) {
        const refreshButton = element("memory-refresh-button");
        if (refreshButton) {
            refreshButton.disabled = isBusy;
        }
    }

    function refreshLocalizedText() {
        render();
    }

    function isCurrentRequest(generation, sessionName) {
        return generation === refreshGeneration
            && sessionName === String(getSessionName() || "").trim();
    }

    return {
        afterSessionChange,
        initialize,
        refresh,
        refreshLocalizedText,
    };
}

function localDateTimeValue(value) {
    if (!value) {
        return "";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
        return "";
    }
    const local = new Date(date.getTime() - date.getTimezoneOffset() * 60000);
    return local.toISOString().slice(0, 16);
}
