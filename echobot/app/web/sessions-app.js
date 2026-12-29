import { createPageStatus } from "./modules/page-status.js";
import { createDirtyFormGuard } from "./modules/dirty-form-guard.js";
import { adminSessionQuery, sessionPage } from "./features/sessions/list.js";
import { optimizationEnabled } from "./modules/optimizations.js";
import { initShellI18n } from "./shell-i18n.js?v=language-menu-1&uiux=2&scope=sessions";
import { initShellDisplayMode } from "./shell-display-mode.js?v=session-centered-2";
import { requestJson } from "./modules/api.js";
import {
    initShellSessionLinks,
    rememberShellSessionName,
} from "./shell-session-links.js?v=admin-sessions-1";
import { normalizeRouteMode as normalizeRoute, routeModeLabel } from "./features/sessions/route-mode.js";
import { initSetupNavigation } from "./modules/admin-workspace.js";

const state = {
    sessions: [],
    page: 1,
    pagination: { total: 0, pages: 1 },
    pageRequest: null,
    legacySessionList: false,
    characters: [],
    channelIntegrations: [],
    editingSessionName: "",
    busy: false,
    statusKey: "sessions.loading",
    statusParams: {},
    statusRaw: "",
};

const DOM = {
    newButton: document.getElementById("sessions-new"),
    createForm: document.getElementById("sessions-create-form"),
    create: document.getElementById("sessions-create"),
    createName: document.getElementById("sessions-create-name"),
    createCharacter: document.getElementById("sessions-create-character"),
    createRouteMode: document.getElementById("sessions-create-route-mode"),
    createChannelType: document.getElementById("sessions-create-channel-type"),
    createChannelIntegration: document.getElementById("sessions-create-channel-integration"),
    editForm: document.getElementById("sessions-edit-form"),
    editTitle: document.getElementById("sessions-edit-title"),
    editCharacter: document.getElementById("sessions-edit-character"),
    editRouteMode: document.getElementById("sessions-edit-route-mode"),
    editChannelType: document.getElementById("sessions-edit-channel-type"),
    editChannelIntegration: document.getElementById("sessions-edit-channel-integration"),
    editSave: document.getElementById("sessions-edit-save"),
    editCancel: document.getElementById("sessions-edit-cancel"),
    list: document.getElementById("sessions-list"),
    browser: document.getElementById("sessions-browser"),
    search: document.getElementById("sessions-search"),
    filter: document.getElementById("sessions-filter"),
    prev: document.getElementById("sessions-prev"),
    next: document.getElementById("sessions-next"),
    range: document.getElementById("sessions-range"),
    refresh: document.getElementById("sessions-refresh"),
    status: document.getElementById("sessions-status"),
};

let setupNavigation = null;
let searchTimer = null;
let choicesGeneration = 0;
const i18n = initShellI18n({
    onChange: () => {
        displayMode.refresh();
        render();
        refreshStatus();
        setupNavigation?.refresh();
    },
});
const { refreshStatus, setStatusKey, setRawStatus } = createPageStatus({
    state,
    output: DOM.status,
    t: i18n.t,
    restoreKey: true,
    trim: true,
});
const displayMode = initShellDisplayMode({ t: i18n.t });
initShellSessionLinks();
const creationGuard = createDirtyFormGuard({ form: DOM.createForm });
const bindingGuard = createDirtyFormGuard({
    form: DOM.editForm,
    confirmDiscard: () => window.confirm(i18n.t("admin.unsavedChangesConfirm")),
});
setupNavigation = initSetupNavigation({ step: 3, t: i18n.t, onSkip: renderList });

function showPage(page) {
    if (usesAdminSessionList()) {
        void loadSessions(page);
        return;
    }
    state.page = page;
    renderList();
}
DOM.search.addEventListener("input", () => {
    if (!usesAdminSessionList()) {
        showPage(1);
        return;
    }
    state.pageRequest?.abort();
    state.pageRequest = null;
    DOM.list.setAttribute("aria-busy", "true");
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => void loadSessions(1), 250);
});
window.addEventListener("pagehide", () => {
    clearTimeout(searchTimer);
    state.pageRequest?.abort();
    state.pageRequest = null;
});
window.addEventListener("pageshow", event => {
    if (event.persisted) void loadSessions();
});
DOM.filter.addEventListener("change", () => showPage(1));
DOM.prev.addEventListener("click", () => showPage(state.page - 1));
DOM.next.addEventListener("click", () => showPage(state.page + 1));

DOM.createForm?.addEventListener("submit", (event) => {
    event.preventDefault();
    void createSession();
});
DOM.createCharacter?.addEventListener("change", () => {
    applyCharacterDefaultsToSessionForm(DOM.createCharacter, {
        channelType: DOM.createChannelType,
        channelIntegration: DOM.createChannelIntegration,
    });
});
DOM.createChannelIntegration?.addEventListener("change", () => {
    syncChannelTypeFromIntegration(DOM.createChannelIntegration, DOM.createChannelType);
});
DOM.editForm?.addEventListener("submit", (event) => {
    event.preventDefault();
    void saveSessionBinding();
});
DOM.editCharacter?.addEventListener("change", () => {
    applyCharacterDefaultsToSessionForm(DOM.editCharacter, {
        channelType: DOM.editChannelType,
        channelIntegration: DOM.editChannelIntegration,
    });
});
DOM.editChannelIntegration?.addEventListener("change", () => {
    syncChannelTypeFromIntegration(DOM.editChannelIntegration, DOM.editChannelType);
});
DOM.editCancel?.addEventListener("click", () => {
    clearEditForm();
});
DOM.refresh?.addEventListener("click", () => {
    void refreshWorkspace();
});
DOM.list?.addEventListener("click", event => {
    const trigger = event.target.closest('[data-session-action="more"]');
    if (trigger) openMoreActions(trigger, trigger.dataset.sessionName);
});

DOM.newButton.addEventListener("click", () => showCreation(DOM.createForm.hidden));
window.addEventListener("hashchange", () => showCreation(location.hash === "#new"));
void refreshWorkspace().then(() => {
    if (location.hash === "#new") showCreation(true);
});

function showCreation(open) {
    DOM.createForm.hidden = !open;
    DOM.newButton.setAttribute("aria-expanded", String(open));
    if (open) DOM.createName.focus();
    else {
        if (location.hash === "#new") history.replaceState(null, "", location.pathname + location.search);
        DOM.newButton.focus();
    }
}

function usesAdminSessionList() {
    return optimizationEnabled("sessionList") && !state.legacySessionList;
}

async function refreshWorkspace() {
    // Page changes only need summaries. Load the form choices independently.
    await Promise.all([loadSessions(), loadChoices()]);
}

async function loadChoices() {
    const generation = ++choicesGeneration;
    const [characters, channels] = await Promise.allSettled([
        requestJson("/api/character-profiles"),
        requestJson("/api/channel-integrations"),
    ]);
    if (generation !== choicesGeneration) return;
    if (Array.isArray(characters.value?.characters)) state.characters = characters.value.characters;
    if (Array.isArray(channels.value?.integrations)) state.channelIntegrations = channels.value.integrations;
    renderCreateOptions();
}

async function fetchList(page, signal) {
    if (usesAdminSessionList()) {
        const params = adminSessionQuery({ query: DOM.search.value, mode: DOM.filter.value, page });
        try {
            const result = await requestJson("/api/admin/sessions?" + params, {signal, cache: "no-store"});
            if (!Array.isArray(result?.items) || result.items.length > 50) {
                throw new Error(i18n.t("admin.unknown"));
            }
            return result;
        } catch (error) {
            // Only an older server missing this route should trigger the compatibility path.
            if (signal.aborted || error.status !== 404) throw error;
            state.legacySessionList = true;
        }
    }
    const items = await requestJson("/api/sessions", {signal});
    return {items, total: items.length, page, pages: 1};
}

async function loadSessions(page = state.page) {
    clearTimeout(searchTimer);
    state.pageRequest?.abort();
    const controller = new AbortController();
    state.pageRequest = controller;
    DOM.list.setAttribute("aria-busy", "true");
    setStatusKey("sessions.loading");
    try {
        const result = await fetchList(page, controller.signal);
        if (controller.signal.aborted) return;
        state.sessions = result.items;
        state.pagination = { total: result.total, pages: result.pages };
        state.page = result.page;
        renderList();
        setStatusKey("sessions.ready", { count: result.items.length });
    } catch (error) {
        if (controller.signal.aborted) return;
        state.sessions = [];
        state.pagination = { total: 0, pages: 1 };
        state.page = 1;
        DOM.list.replaceChildren();
        DOM.range.textContent = "";
        DOM.prev.disabled = DOM.next.disabled = true;
        setStatusKey("sessions.loadFailed", {message: error.message || String(error)});
    } finally {
        if (state.pageRequest === controller) {
            state.pageRequest = null;
            DOM.list.setAttribute("aria-busy", "false");
        }
    }
}

function render() {
    renderCreateOptions();
    renderList();
}

function renderList() {
    const enabled = optimizationEnabled("sessionList");
    DOM.browser.hidden = !enabled;
    const page = usesAdminSessionList()
        ? { ...state.pagination, current: state.page, items: state.sessions }
        : sessionPage(state.sessions, {
            query: enabled ? DOM.search.value : "",
            mode: enabled ? DOM.filter.value : "",
            page: state.page,
            size: enabled ? 50 : Math.max(1, state.sessions.length),
        });
    state.page = page.current;
    DOM.prev.disabled = page.current <= 1;
    DOM.next.disabled = page.current >= page.pages;
    DOM.range.textContent = i18n.t("sessions.range", {
        count: page.total, page: page.current, pages: page.pages,
    });
    DOM.list.replaceChildren();
    if (!page.total) {
        const empty = document.createElement("p");
        empty.className = "session-admin-empty";
        const filtered = enabled && (DOM.search.value.trim() || DOM.filter.value);
        empty.textContent = i18n.t(filtered ? "sessions.noResults" : "sessions.empty");
        DOM.list.appendChild(empty);
        return;
    }
    const fragment = document.createDocumentFragment();
    for (const session of page.items) fragment.appendChild(buildSessionCard(session));
    DOM.list.appendChild(fragment);
}

function renderCreateOptions() {
    const characters = [
        ["", i18n.t("sessions.useDefaultCharacter")],
        ...state.characters.map(({ name }) => [String(name || ""), String(name || "")]),
    ];
    const integrations = [
        ["", i18n.t("sessions.noChannelIntegration")],
        ...state.channelIntegrations.map(item => [String(item.id || ""), channelLabel(item)]),
    ];
    const types = channelTypeOptions();
    for (const form of ["create", "edit"]) {
        renderOptions(DOM[form + "Character"], characters);
        renderOptions(DOM[form + "ChannelType"], types);
        renderOptions(DOM[form + "ChannelIntegration"], integrations);
    }
}

function renderOptions(select, options) {
    if (!select) return;
    const selected = select.value;
    select.replaceChildren(...options.map(([value, label]) => new Option(label, value)));
    select.value = selected;
}

function channelTypeOptions() {
    const options = [
        ["", i18n.t("sessions.noChannelBinding")],
        ["web", i18n.t("channels.web")],
        ["telegram", i18n.t("channels.telegram")],
        ["discord", i18n.t("channels.discord")],
        ["line", i18n.t("channels.line")],
        ["whatsapp", i18n.t("channels.whatsapp")],
        ["qq", i18n.t("channels.qq")],
    ];
    const existingTypes = new Set(options.map(([value]) => value));
    state.channelIntegrations.forEach((integration) => {
        const type = String(integration.type || integration.id || "").trim();
        if (!type || existingTypes.has(type)) {
            return;
        }
        existingTypes.add(type);
        options.push([type, channelLabel(integration)]);
    });
    return options;
}

function buildSessionCard(session) {
    const sessionName = String(session.name || "default");
    const card = document.createElement("article");
    card.className = "session-admin-card";

    const header = document.createElement("div");
    header.className = "session-admin-card-header";

    const title = document.createElement("h3");
    title.textContent = sessionName;
    header.appendChild(title);

    const count = document.createElement("span");
    count.textContent = i18n.t("sessions.messageCount", {
        count: session.message_count || 0,
    });
    header.appendChild(count);
    card.appendChild(header);

    const meta = document.createElement("p");
    meta.className = "session-admin-meta";
    meta.textContent = [
        i18n.t("sessions.updatedAt", {
            value: formatTimestamp(session.updated_at) || "-",
        }),
        i18n.t("sessions.roleMeta", {
            role: String(session.role_name || "default"),
        }),
        i18n.t("sessions.routeMeta", {
            route: routeModeLabel(normalizeRouteMode(session.route_mode), i18n.t),
        }),
        i18n.t("sessions.channelMeta", {
            channel: sessionChannelLabel(session),
        }),
    ].join(" · ");
    card.appendChild(meta);

    const actions = document.createElement("div");
    actions.className = "session-admin-card-actions";
    actions.appendChild(buildSessionLink(
        "sessions.continueChat",
        `/messenger?session_name=${encodeURIComponent(sessionName)}`,
        { action: "continue", primary: true },
    ));
    actions.appendChild(buildActionButton("sessions.moreActions", "more", sessionName, {
        ariaLabelKey: "sessions.moreActionsFor",
    }));
    card.appendChild(actions);
    return card;
}

function buildActionButton(labelKey, action, sessionName, options = {}) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.sessionAction = action;
    button.dataset.sessionName = sessionName;
    button.disabled = state.busy;
    button.textContent = i18n.t(labelKey);
    if (options.ariaLabelKey) {
        button.setAttribute("aria-label", i18n.t(options.ariaLabelKey, { session: sessionName }));
        button.setAttribute("aria-haspopup", "dialog");
    }
    if (options.danger) {
        button.className = "session-admin-danger";
    }
    return button;
}

function buildSessionLink(labelKey, href, options = {}) {
    const link = document.createElement("a");
    const setup = new URLSearchParams(location.search).get("setup") === "1";
    link.href = setup && href.startsWith("/messenger?") ? `${href}&setup=1` : href;
    link.textContent = i18n.t(labelKey);
    if (options.action) {
        link.dataset.sessionAction = options.action;
    }
    if (options.primary) {
        link.className = "session-admin-primary-action";
    }
    return link;
}

function openMoreActions(trigger, sessionName) {
    const dialog = document.createElement("dialog");
    dialog.className = "session-action-dialog";
    dialog.dataset.sessionActionsFor = sessionName;
    dialog.setAttribute("aria-label", i18n.t("sessions.moreActionsFor", { session: sessionName }));
    const title = document.createElement("h2");
    title.textContent = sessionName;
    dialog.appendChild(title);
    const actions = document.createElement("div");
    actions.className = "session-action-dialog-actions";
    actions.appendChild(buildSessionLink("sessions.openStage", `/stage?session_name=${encodeURIComponent(sessionName)}`));
    actions.appendChild(buildActionButton("sessions.useInConsole", "console", sessionName));
    actions.appendChild(buildActionButton("sessions.edit", "edit", sessionName));
    actions.appendChild(buildActionButton("sessions.rename", "rename", sessionName));
    actions.appendChild(buildActionButton("sessions.delete", "delete", sessionName, { danger: true }));
    actions.appendChild(buildActionButton("work.close", "close-more", sessionName));
    dialog.appendChild(actions);
    dialog.addEventListener("click", event => {
        const button = event.target.closest("button[data-session-action]");
        if (!button && event.target !== dialog) return;
        dialog.close();
        const action = button?.dataset.sessionAction;
        if (action === "console") void useInConsole(sessionName);
        if (action === "edit") void editSession(sessionName);
        if (action === "rename") void renameSession(sessionName);
        if (action === "delete") void deleteSession(sessionName);
    });
    dialog.addEventListener("close", () => {
        dialog.remove();
        if (document.activeElement === document.body) trigger.focus();
    }, { once: true });
    document.body.appendChild(dialog);
    dialog.showModal();
}

async function createSession() {
    if (state.busy) {
        return;
    }
    const nextName = String((DOM.createName && DOM.createName.value) || "").trim();
    if (!nextName) {
        setStatusKey("sessions.nameRequired");
        return;
    }
    const roleName = String((DOM.createCharacter && DOM.createCharacter.value) || "").trim();
    const routeMode = normalizeRouteMode(
        (DOM.createRouteMode && DOM.createRouteMode.value) || "",
    );
    const channelType = String((DOM.createChannelType && DOM.createChannelType.value) || "").trim();
    const channelIntegrationId = String(
        (DOM.createChannelIntegration && DOM.createChannelIntegration.value) || "",
    ).trim();
    setBusy(true);
    setStatusKey("sessions.creating");
    try {
        const created = await requestJson("/api/sessions", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                name: nextName,
                role_name: roleName || undefined,
                route_mode: routeMode || undefined,
                channel_type: channelType || undefined,
                channel_integration_id: channelIntegrationId || undefined,
            }),
        });
        showCreation(false);
        rememberShellSessionName(nextName);
        if (DOM.createName) {
            DOM.createName.value = "";
            creationGuard.clear();
        }
        await loadSessions();
        setStatusKey("sessions.created", { session: nextName });
        const confirmedName = String(created && created.name || "").trim();
        if (new URLSearchParams(location.search).get("setup") === "1" && confirmedName) {
            setupNavigation?.setSession(confirmedName);
        }
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.createFailed", {
            message: error.message || String(error),
        }));
    } finally {
        setBusy(false);
    }
}

function syncChannelTypeFromIntegration(integrationSelect, channelTypeSelect) {
    const integrationId = String(
        (integrationSelect && integrationSelect.value) || "",
    ).trim();
    const integration = state.channelIntegrations
        .find((item) => String(item.id || "") === integrationId);
    if (!integration) {
        return;
    }
    const type = String(integration.type || integration.id || "").trim();
    if (type && channelTypeSelect) {
        channelTypeSelect.value = type;
    }
}

function applyCharacterDefaultsToSessionForm(characterSelect, targets) {
    const characterName = String(
        (characterSelect && characterSelect.value) || "",
    ).trim();
    const character = state.characters.find(
        (item) => String(item.name || "") === characterName,
    );
    if (!character) {
        return;
    }
    const channelType = String(character.default_channel_type || "").trim();
    const channelIntegrationId = String(
        character.default_channel_integration_id || "",
    ).trim();
    if (channelType && targets.channelType) {
        targets.channelType.value = channelType;
    }
    if (channelIntegrationId && targets.channelIntegration) {
        targets.channelIntegration.value = channelIntegrationId;
    }
}

function channelLabel(integration) {
    const name = String(integration && integration.name || integration && integration.id || "");
    if (integration && integration.enabled === false) {
        return `${name} · ${i18n.t("channelTargets.disabled")}`;
    }
    if (integration && integration.running === false) {
        return `${name} · ${i18n.t("channelTargets.notRunning")}`;
    }
    return name;
}

function sessionChannelLabel(session) {
    const integrationId = String(session.channel_integration_id || "").trim();
    const channelType = String(session.channel_type || "").trim();
    if (integrationId) {
        const integration = state.channelIntegrations.find(
            (item) => String(item.id || "") === integrationId,
        );
        return integration ? channelLabel(integration) : integrationId;
    }
    if (channelType) {
        return channelType;
    }
    return i18n.t("sessions.noChannelBinding");
}

// An unset mode on the management form must keep its chat-only default.
function normalizeRouteMode(routeMode) {
    return normalizeRoute(routeMode, "chat_only");
}

async function useInConsole(sessionName) {
    const normalizedName = String(sessionName || "").trim();
    if (!normalizedName || state.busy) {
        return;
    }
    setBusy(true);
    setStatusKey("sessions.usingInConsole");
    try {
        await requestJson("/api/sessions/current", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: normalizedName }),
        });
        rememberShellSessionName(normalizedName);
        window.location.href = "/console";
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.useInConsoleFailed", {
            message: error.message || String(error),
        }));
        setBusy(false);
    }
}

async function renameSession(sessionName) {
    const currentName = String(sessionName || "").trim();
    if (!currentName || state.busy) {
        return;
    }
    const rawName = window.prompt(i18n.t("sessions.renamePrompt"), currentName);
    const nextName = String(rawName || "").trim();
    if (!nextName || nextName === currentName) {
        return;
    }
    setBusy(true);
    setStatusKey("sessions.renaming");
    try {
        await requestJson(`/api/sessions/${encodeURIComponent(currentName)}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ name: nextName }),
        });
        rememberShellSessionName(nextName);
        await loadSessions();
        setStatusKey("sessions.renamed", { session: nextName });
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.renameFailed", {
            message: error.message || String(error),
        }));
    } finally {
        setBusy(false);
    }
}

async function editSession(sessionName) {
    const normalizedName = String(sessionName || "").trim();
    if (!normalizedName || state.busy) {
        return;
    }
    if (!bindingGuard.confirmDiscard()) return;
    setBusy(true);
    setStatusKey("sessions.loadingBinding", { session: normalizedName });
    try {
        const detail = optimizationEnabled("sessionList")
            ? state.sessions.find(item => item.name === normalizedName)
            : await requestJson(`/api/sessions/${encodeURIComponent(normalizedName)}`);
        if (!detail) throw new Error(i18n.t("sessions.noResults"));
        state.editingSessionName = normalizedName;
        if (DOM.editTitle) {
            DOM.editTitle.textContent = i18n.t("sessions.editBindingFor", {
                session: normalizedName,
            });
        }
        renderCreateOptions();
        if (DOM.editCharacter) {
            DOM.editCharacter.value = String(detail.role_name || "");
        }
        if (DOM.editRouteMode) {
            DOM.editRouteMode.value = normalizeRouteMode(detail.route_mode || "chat_only");
        }
        if (DOM.editChannelType) {
            DOM.editChannelType.value = String(detail.channel_type || "");
        }
        if (DOM.editChannelIntegration) {
            DOM.editChannelIntegration.value = String(detail.channel_integration_id || "");
        }
        if (DOM.editForm) {
            DOM.editForm.hidden = false;
            DOM.editForm.scrollIntoView({ block: "nearest" });
        }
        setStatusKey("sessions.bindingReady", { session: normalizedName });
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.bindingLoadFailed", {
            message: error.message || String(error),
        }));
    } finally {
        setBusy(false);
    }
    if (state.editingSessionName === normalizedName) DOM.editCharacter?.focus();
}

async function saveSessionBinding() {
    const sessionName = state.editingSessionName;
    if (!sessionName || state.busy) {
        return;
    }
    const roleName = String((DOM.editCharacter && DOM.editCharacter.value) || "").trim();
    const routeMode = normalizeRouteMode(
        (DOM.editRouteMode && DOM.editRouteMode.value) || "",
    );
    const channelType = String((DOM.editChannelType && DOM.editChannelType.value) || "").trim();
    const channelIntegrationId = String(
        (DOM.editChannelIntegration && DOM.editChannelIntegration.value) || "",
    ).trim();
    setBusy(true);
    setStatusKey("sessions.savingBinding", { session: sessionName });
    try {
        await requestJson(`/api/sessions/${encodeURIComponent(sessionName)}/configuration`, {
            method: "PUT",
            headers: {
                "Content-Type": "application/json",
                ...(optimizationEnabled("sessionList") ? { Prefer: "return=minimal" } : {}),
            },
            body: JSON.stringify({
                role_name: roleName || "default",
                route_mode: routeMode || "chat_only",
                channel_type: channelType,
                channel_integration_id: channelIntegrationId,
            }),
        });
        clearEditForm();
        await loadSessions();
        setStatusKey("sessions.bindingSaved", { session: sessionName });
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.bindingSaveFailed", {
            message: error.message || String(error),
        }));
    } finally {
        setBusy(false);
    }
}

function clearEditForm() {
    bindingGuard.clear();
    state.editingSessionName = "";
    if (DOM.editForm) {
        DOM.editForm.hidden = true;
    }
}

async function deleteSession(sessionName) {
    const normalizedName = String(sessionName || "").trim();
    if (!normalizedName || state.busy) {
        return;
    }
    if (!window.confirm(i18n.t("sessions.deleteConfirm", { session: normalizedName }))) {
        return;
    }
    setBusy(true);
    setStatusKey("sessions.deleting");
    try {
        await requestJson(`/api/sessions/${encodeURIComponent(normalizedName)}`, {
            method: "DELETE",
        });
        await loadSessions();
        setStatusKey("sessions.deleted", { session: normalizedName });
    } catch (error) {
        console.error(error);
        setRawStatus(i18n.t("sessions.deleteFailed", {
            message: error.message || String(error),
        }));
    } finally {
        setBusy(false);
    }
}

function setBusy(isBusy) {
    state.busy = isBusy;
    [DOM.create, DOM.refresh, DOM.editSave, DOM.editCancel].forEach((button) => {
        if (button) {
            button.disabled = isBusy;
        }
    });
    [
        DOM.createName,
        DOM.createCharacter,
        DOM.createRouteMode,
        DOM.createChannelType,
        DOM.createChannelIntegration,
        DOM.editCharacter,
        DOM.editRouteMode,
        DOM.editChannelType,
        DOM.editChannelIntegration,
    ].forEach((field) => {
        if (field) {
            field.disabled = isBusy;
        }
    });
    DOM.list?.querySelectorAll("button").forEach((button) => {
        button.disabled = isBusy;
    });
}

function formatTimestamp(value) {
    if (!value) {
        return "";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
        return String(value);
    }
    return new Intl.DateTimeFormat(i18n.language || "en", {
        dateStyle: "medium",
        timeStyle: "short",
    }).format(date);
}
