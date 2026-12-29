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
    let insights = null;
    let previewToken = 0;
    let searchTimer;
    let previewError = false;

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
        element("memory-search-input")?.addEventListener("input", () => {
            clearTimeout(searchTimer);
            previewToken += 1;
            const generation = refreshGeneration;
            const session = activeSessionName;
            searchTimer = setTimeout(async () => {
                if (!session || !isCurrentRequest(generation, session)) return;
                await refreshInsights(generation, session);
                if (isCurrentRequest(generation, session)) renderInsights();
            }, 250);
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
        clearTimeout(searchTimer);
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
            await refreshInsights(generation, normalizedSession);
            if (!isCurrentRequest(generation, normalizedSession)) return;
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

    async function refreshInsights(generation, sessionName) {
        const token = ++previewToken;
        const search = String(element("memory-search-input")?.value || "").trim();
        try {
            const payload = await requestJson("/api/memory/entries/insights", {
                method: "POST",
                cache: "no-store",
                body: JSON.stringify({
                    session_name: sessionName,
                    query: search,
                    max_context_chars: 4000,
                }),
            });
            if (token === previewToken && isCurrentRequest(generation, sessionName)) {
                previewError = false;
                insights = payload;
            }
        } catch (error) {
            if (token === previewToken && isCurrentRequest(generation, sessionName)) {
                insights = null;
                previewError = true;
            }
        }
    }

    function afterSessionChange(sessionName) {
        clearTimeout(searchTimer);
        previewError = false;
        const input = element("memory-search-input");
        if (input && activeSessionName !== String(sessionName || "").trim()) input.value = "";
        refreshGeneration += 1;
        activeSessionName = String(sessionName || "").trim();
        entries = [];
        insights = null;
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
        renderInsights();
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

    function renderInsights() {
        const budget = element("memory-context-budget");
        const hints = element("memory-review-hints");
        const resultList = element("memory-search-result-list");
        if (!budget || !hints || !resultList) return;
        resultList.replaceChildren();
        if (!insights) {
            budget.textContent = "";
            hints.textContent = previewError ? t("console.memoryPreviewFailed") : "";
            return;
        }
        budget.textContent = t("console.memoryPreviewBudget", {
            used:insights.context_characters, limit:insights.context_budget_characters,
            count:insights.entries?.length || 0,
        });
        const duplicateCount = Array.isArray(insights.duplicate_groups) ? insights.duplicate_groups.length : 0;
        const conflictCount = Array.isArray(insights.possible_conflicts) ? insights.possible_conflicts.length : 0;
        hints.textContent = [
            duplicateCount ? t("console.memoryDuplicateHint", { count: duplicateCount }) : "",
            conflictCount ? t("console.memoryConflictHint", { count: conflictCount }) : "",
        ].filter(Boolean).join(" ");
        const duplicateIds = new Set((insights.duplicate_groups || []).flat());
        const conflictIds = new Set((insights.possible_conflicts || [])
            .flatMap((item) => item.entry_ids || []));
        const selectedIds = new Set(insights.context_entry_ids || []);
        const retrievedIds = new Set(insights.retrieved_entry_ids || []);
        for (const entry of insights.entries || []) {
            resultList.append(createInsightRow(entry, {
                duplicate: duplicateIds.has(entry.memory_id),
                conflict: conflictIds.has(entry.memory_id),
                selected: selectedIds.has(entry.memory_id),
                retrieved: retrievedIds.has(entry.memory_id),
            }));
        }
    }

    function createInsightRow(entry, flags) {
        const row = document.createElement("article");
        row.className = "memory-entry-row memory-search-result";
        const metadata = document.createElement("p");
        metadata.className = "muted-text memory-provenance";
        metadata.textContent = t("console.memoryResultMetadata", {
            id: entry.memory_id,
            source: [entry.source_kind, entry.source_ref].filter(Boolean).join(" · "),
        });
        const content = document.createElement("p");
        content.className = "memory-entry-content";
        content.textContent = entry.content;
        const labels = document.createElement("p");
        labels.className = "muted-text";
        labels.textContent = [
            flags.selected ? t("console.memorySelected") : t("console.memoryNotSelected"),
            flags.retrieved ? t("console.memoryRetrieved") : "",
            flags.duplicate ? t("console.memoryDuplicate") : "",
            flags.conflict ? t("console.memoryConflict") : "",
        ].filter(Boolean).join(" · ");
        row.append(metadata, content, labels);
        return row;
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
            source: [entry.source_kind, entry.source_ref].filter(Boolean).join(" · "),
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
