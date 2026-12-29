import { rememberShellSessionName, storedSessionName as readSessionName } from "../shell-session-links.js?v=site-public-6";
import {
    DEFAULT_SESSION_NAME,
    appState,
    SESSION_SYNC_POLL_INTERVAL_MS,
    audioState,
    chatState,
    roleState,
    sessionState,
} from "../core/store.js";
import { DOM } from "../core/dom.js";
import { createSessionsApi } from "./sessions/api.js?v=admin-boundary-1";
import {
    buildSpokenText,
    findAppendedMessages,
    normalizeHistory,
    renderSessionHistory,
    shouldAnnounceNewMessages,
} from "./sessions/history.js?v=admin-boundary-1";
import { normalizeRouteMode, routeModeLabel } from "./sessions/route-mode.js?v=admin-boundary-1";
import { createSessionSidebarController } from "./sessions/sidebar.js?v=admin-boundary-1";

export function createSessionsModule(deps) {
    const {
        addMessage,
        addSystemMessage,
        announceAssistantMessage = () => {},
        clearMessages,
        formatTimestamp,
        normalizeSessionName,
        requestJson,
        speakText,
        setRunStatus,
        stopSpeechPlayback,
        t = (key) => key,
    } = deps;

    const api = createSessionsApi({
        requestJson: requestJson,
    });
    const sidebar = createSessionSidebarController({
        formatTimestamp: formatTimestamp,
        t: t,
    });

    let roleHooks = {
        syncRolePanelForCurrentSession() {
            return Promise.resolve();
        },
    };
    let runtimeHooks = {
        applyRuntimeContext() {},
        beforeSessionSwitch() {
            return Promise.resolve();
        },
        confirmDiscardChanges() {
            return true;
        },
        markApplied() {},
        markRuntimeDirty() {},
        afterSessionChange() {},
    };
    let sessionRequestToken = 0;
    let syncToken = 0;
    let revision = "";

    function bindRoleHooks(hooks) {
        roleHooks = {
            ...roleHooks,
            ...(hooks || {}),
        };
    }

    function bindRuntimeHooks(hooks) {
        runtimeHooks = {
            ...runtimeHooks,
            ...(hooks || {}),
        };
    }

    async function initializeSessionPanel(defaultSessionName) {
        const requestToken = ++sessionRequestToken;
        sidebar.setSessionControlsBusy(true, t("console.loadingSessions"));

        try {
            const [, sessionSummaries] = await Promise.all([
                loadStageTargets(), api.requestSessionSummaries(),
            ]);
            sidebar.applySessionSummaries(sessionSummaries);

            const initialSessionName = resolveInitialSessionName(defaultSessionName, sessionSummaries);
            const sessionDetail = initialSessionName === defaultSessionName
                ? await api.currentSession()
                : await api.switchCurrentSession(initialSessionName);

            if (requestToken !== sessionRequestToken) {
                return;
            }

            applySessionDetail(sessionDetail);
            await applySessionRuntimeContext(sessionDetail.name, requestToken);
            renderSessionSettings();
            sidebar.setSessionSidebarStatus("");
            startSessionSyncPolling();
        } finally {
            sidebar.setSessionControlsBusy(false);
        }
    }

    async function loadStageTargets() {
        try {
            const payload = await requestJson("/api/channels/stage-targets");
            sessionState.stageTargets = Array.isArray(payload.targets)
                ? payload.targets
                : [];
        } catch (error) {
            console.warn("Unable to load stage targets for session settings", error);
            sessionState.stageTargets = [];
        }
        renderSessionSettings();
    }

    function resolveInitialSessionName(defaultSessionName, sessionSummaries) {
        const storedSessionName = readSessionName();
        const candidateNames = new Set((sessionSummaries || []).map((item) => item.name));

        if (storedSessionName && candidateNames.has(storedSessionName)) {
            return storedSessionName;
        }
        if (defaultSessionName && candidateNames.has(defaultSessionName)) {
            return defaultSessionName;
        }
        if (sessionSummaries && sessionSummaries.length > 0) {
            return sessionSummaries[0].name;
        }
        return defaultSessionName || DEFAULT_SESSION_NAME;
    }

    async function refreshSessionList() {
        if (sessionState.sessionLoading) {
            return;
        }

        sidebar.setSessionControlsBusy(true, t("console.loadingSessions"));
        try {
            const sessionSummaries = await api.requestSessionSummaries();
            sidebar.applySessionSummaries(sessionSummaries);
            sidebar.setSessionSidebarStatus("");
        } catch (error) {
            console.error(error);
            sidebar.setSessionSidebarStatus(error.message || t("console.sessionListLoadFailed"));
            addMessage("system", `${t("console.sessionListLoadFailed")}: ${error.message || error}`, t("console.systemLabel"));
        } finally {
            sidebar.setSessionControlsBusy(false);
        }
    }

    function startSessionSyncPolling() {
        if (sessionState.sessionSyncPollTimerId) {
            return;
        }

        const poll = () => syncCurrentSessionFromServer({
            announceNewMessages: true, refreshSummaries: true,
        });
        function schedule() {
            window.clearInterval(sessionState.sessionSyncPollTimerId);
            sessionState.sessionSyncPollTimerId = window.setInterval(
                poll, document.hidden ? 60000 : SESSION_SYNC_POLL_INTERVAL_MS,
            );
        }
        schedule();
        document.addEventListener("visibilitychange", () => {
            schedule();
            if (!document.hidden) void poll();
        });
    }

    async function syncCurrentSessionFromServer(options = {}) {
        const busy = () => chatState.chatBusy || chatState.activeChatJobId;
        if (sessionState.sessionLoading || (!options.force && (sessionState.sessionSyncInFlight || busy()))) {
            return;
        }
        const sessionName = normalizeSessionName(
            options.sessionName || sessionState.currentSessionName || DEFAULT_SESSION_NAME,
        );
        const requestToken = sessionRequestToken;
        const token = ++syncToken;
        const outdated = () => token !== syncToken || requestToken !== sessionRequestToken
            || sessionName !== sessionState.currentSessionName || (!options.force && busy());
        sessionState.sessionSyncInFlight = true;
        try {
            const detail = await api.syncSession(
                sessionName, revision, sessionState.currentSessionHistory.length,
            );
            if (outdated() || detail.mode === "unchanged") return;
            if (!options.force && !detail.mode && detail.updated_at === sessionState.currentSessionUpdatedAt
                && (!detail.revision || detail.revision === revision)) return;
            // Remove only this turn's temporary nodes, after the server confirms the append.
            if (detail.mode === "append") options.removePreview?.();
            applySessionDetail(detail, {
                announceNewMessages: Boolean(options.announceNewMessages),
                preserveRuntimeSelection: true,
            });
            if (options.refreshSummaries) {
                const summaries = await api.requestSessionSummaries();
                if (!outdated()) sidebar.applySessionSummaries(summaries);
            }
        } catch (error) {
            if (options.force && !outdated()) revision = "";
            console.error("Failed to sync session detail", error);
        } finally {
            if (token === syncToken) sessionState.sessionSyncInFlight = false;
        }
    }

    async function handleSessionListClick(event) {
        const actionButton = event.target.closest("[data-session-action]");
        if (!actionButton || !DOM.sessionList || !DOM.sessionList.contains(actionButton)) {
            return;
        }

        const action = actionButton.dataset.sessionAction || "";
        const sessionName = actionButton.dataset.sessionName || "";
        if (!sessionName) {
            return;
        }

        if (action === "switch") {
            await switchSession(sessionName);
        }
    }

    async function switchSession(sessionName) {
        if (
            chatState.chatBusy
            || sessionState.sessionLoading
            || !sessionName
            || sessionName === sessionState.currentSessionName
        ) {
            return;
        }
        if (!runtimeHooks.confirmDiscardChanges()) {
            sidebar.renderSessionList(sessionState.sessions);
            return;
        }

        stopSpeechPlayback();
        await runtimeHooks.beforeSessionSwitch();
        const requestToken = ++sessionRequestToken;
        sidebar.setSessionControlsBusy(true, t("console.switchingSession"));

        try {
            const sessionDetail = await api.switchCurrentSession(sessionName);
            if (requestToken !== sessionRequestToken) {
                return;
            }
            applySessionDetail(sessionDetail);
            await applySessionRuntimeContext(sessionDetail.name, requestToken);
            sidebar.setSessionSidebarStatus("");
            setRunStatus(t("console.sessionSwitched", { session: sessionDetail.name }));
        } catch (error) {
            console.error(error);
            sidebar.setSessionSidebarStatus(error.message || t("console.sessionSwitchFailed"));
            addMessage("system", `${t("console.sessionSwitchFailed")}: ${error.message || error}`, t("console.systemLabel"));
        } finally {
            sidebar.setSessionControlsBusy(false);
        }
    }

    function applySessionDetail(sessionDetail, options = {}) {
        const sessionName = normalizeSessionName(sessionDetail.name || DEFAULT_SESSION_NAME);
        const previousSessionName = sessionState.currentSessionName;
        const previous = sessionState.currentSessionHistory;
        const incoming = normalizeHistory(sessionDetail.history);
        const append = sessionDetail.mode === "append" && sessionName === previousSessionName;
        const nextHistory = append ? previous.concat(incoming) : incoming;
        const announce = shouldAnnounceNewMessages(options, sessionName, previousSessionName, previous);
        const appendedMessages = announce
            ? (append ? incoming : findAppendedMessages(previous, nextHistory))
            : [];
        revision = sessionDetail.revision || "";
        sessionState.currentSessionName = sessionName;
        sessionState.currentSessionUpdatedAt = String(sessionDetail.updated_at || "").trim();
        sessionState.currentSessionHistory = nextHistory;
        if (
            sessionName !== previousSessionName
            || !options.preserveRuntimeSelection
        ) {
            roleState.currentRoleName = sessionDetail.role_name || "default";
            sessionState.currentRouteMode = normalizeRouteMode(sessionDetail.route_mode);
            sessionState.runtimeContext = null;
        }

        DOM.sessionLabel.textContent = t("console.sessionLabel", { session: sessionName });
        rememberShellSessionName(sessionName);
        sidebar.syncRouteModeSelect();
        renderSessionSettings();
        runtimeHooks.afterSessionChange(sessionName);

        const pane = DOM.messages;
        const keepPosition = options.preserveRuntimeSelection && pane
            && pane.scrollHeight - pane.clientHeight - pane.scrollTop > 48;
        const oldTop = pane?.scrollTop;
        // Remove the empty history placeholder on the very first message.
        renderSessionHistory(append ? incoming : nextHistory, {
            append: append && previous.length > 0,
            preserveScroll: keepPosition,
            addMessage: addMessage,
            addSystemMessage: addSystemMessage,
            clearMessages: clearMessages,
            t: t,
        });
        if (keepPosition && (!append || !previous.length)) pane.scrollTop = oldTop;
        sidebar.renderSessionList(sessionState.sessions);
        sidebar.updateSessionSidebarSummary();
        void roleHooks.syncRolePanelForCurrentSession();
        if (appendedMessages.length > 0) {
            void handleAppendedMessages(appendedMessages);
        }
    }

    async function applySessionRuntimeContext(sessionName, requestToken) {
        try {
            const context = await api.requestSessionRuntimeContext(sessionName);
            if (
                requestToken !== sessionRequestToken
                || sessionName !== sessionState.currentSessionName
            ) {
                return;
            }
            sessionState.runtimeContext = context;
            roleState.currentRoleName = String(context.role_name || "default");
            sessionState.currentRouteMode = normalizeRouteMode(context.route_mode);
            sidebar.syncRouteModeSelect();
            renderSessionSettings();
            await runtimeHooks.applyRuntimeContext(context);
            await roleHooks.syncRolePanelForCurrentSession();
            runtimeHooks.markApplied();
        } catch (error) {
            if (
                requestToken === sessionRequestToken
                && sessionName === sessionState.currentSessionName
            ) {
                console.warn("Unable to load Session runtime context", error);
            }
        }
    }

    function renderSessionSettings() {
        const sessionName = sessionState.currentSessionName || DEFAULT_SESSION_NAME;
        const roleName = roleState.currentRoleName || "default";
        const routeMode = normalizeRouteMode(sessionState.currentRouteMode);
        const sourceLabel = sessionSourceLabel(sessionName);
        const modelLabel = sessionModelProfileLabel(roleName);
        const updatedLabel = formatTimestamp(sessionState.currentSessionUpdatedAt)
            || t("console.noUpdatedTime");

        setText(sessionSettingsElement("current"), sessionName);
        setText(sessionSettingsElement("source"), sourceLabel);
        setText(sessionSettingsElement("role"), roleName);
        setText(sessionSettingsElement("model"), modelLabel);
        setText(sessionSettingsElement("route"), routeModeLabel(routeMode, t));
        setText(sessionSettingsElement("updated"), updatedLabel);
        updateSessionLink(DOM.consoleNavStageLink, "/stage", sessionName);
        updateSessionLink(DOM.consoleNavMessengerLink, "/messenger", sessionName);
    }

    function sessionSettingsElement(key) {
        return document.getElementById(`session-settings-${key}`);
    }

    function sessionSourceLabel(sessionName) {
        const target = findStageTarget(sessionName);
        if (!target) {
            return t("console.sessionSourceManual");
        }
        const label = String(
            target.display_name || target.label || target.channel || "",
        ).trim();
        return label || t("console.sessionSourceManual");
    }

    function findStageTarget(sessionName) {
        const normalizedSessionName = String(sessionName || "").trim();
        return (sessionState.stageTargets || []).find((target) => (
            target
            && String(target.session_name || "").trim() === normalizedSessionName
        )) || null;
    }

    function sessionModelProfileLabel(roleName) {
        const modelProfiles = appState.config && appState.config.model_profiles
            ? appState.config.model_profiles
            : {};
        const roleBindings = modelProfiles && typeof modelProfiles.role_bindings === "object"
            ? modelProfiles.role_bindings
            : {};
        const profileId = String(
            roleBindings[roleName] || modelProfiles.active_profile_id || "",
        ).trim();
        if (!profileId) {
            return "-";
        }
        const profiles = Array.isArray(modelProfiles.profiles)
            ? modelProfiles.profiles
            : [];
        const profile = profiles.find((item) => (
            item && String(item.profile_id || "") === profileId
        ));
        return String((profile && profile.label) || profileId);
    }

    function updateSessionLink(linkElement, pathname, sessionName) {
        if (!linkElement) {
            return;
        }
        const url = new URL(pathname, window.location.origin);
        url.searchParams.set("session_name", sessionName || DEFAULT_SESSION_NAME);
        linkElement.href = `${url.pathname}${url.search}`;
    }

    function setText(element, text) {
        if (element) {
            element.textContent = String(text || "").trim() || "-";
        }
    }

    async function handleAppendedMessages(messages) {
        const spokenText = buildSpokenText(messages);
        if (!spokenText) {
            return;
        }

        setRunStatus(t("console.newSessionMessage"));
        announceAssistantMessage(spokenText);
        if (!audioState.ttsEnabled) {
            return;
        }

        try {
            await speakText(spokenText);
        } catch (error) {
            console.error("Failed to speak synced session messages", error);
        }
    }

    async function handleRouteModeChange() {
        if (
            !DOM.routeModeSelect
            || chatState.chatBusy
            || sessionState.sessionLoading
            || chatState.activeChatJobId
        ) {
            sidebar.syncRouteModeSelect();
            return;
        }

        const nextRouteMode = normalizeRouteMode(DOM.routeModeSelect.value);
        const currentRouteMode = normalizeRouteMode(sessionState.currentRouteMode);
        if (nextRouteMode === currentRouteMode) {
            sidebar.syncRouteModeSelect();
            return;
        }

        sessionState.currentRouteMode = nextRouteMode;
        sidebar.syncRouteModeSelect();
        renderSessionSettings();
        runtimeHooks.markRuntimeDirty();
        setRunStatus(t("console.routeModeSwitched", {
            mode: routeModeLabel(nextRouteMode, t),
        }));
    }

    return {
        applySessionDetail: applySessionDetail,
        applySessionSummaries: sidebar.applySessionSummaries,
        bindRoleHooks: bindRoleHooks,
        bindRuntimeHooks: bindRuntimeHooks,
        handleRouteModeChange: handleRouteModeChange,
        handleSessionListClick: handleSessionListClick,
        initializeSessionPanel: initializeSessionPanel,
        refreshSessionList: refreshSessionList,
        renderSessionList: sidebar.renderSessionList,
        refreshSessionSettings: renderSessionSettings,
        refreshLocalizedText() {
            const sessionName = sessionState.currentSessionName || DEFAULT_SESSION_NAME;
            if (DOM.sessionLabel) {
                DOM.sessionLabel.textContent = t("console.sessionLabel", { session: sessionName });
            }
            renderSessionSettings();
            sidebar.refreshLocalizedText();
        },
        requestSessionDetail: api.requestSessionDetail,
        requestSessionSummaries: api.requestSessionSummaries,
        syncCurrentSessionFromServer: syncCurrentSessionFromServer,
        updateSessionRuntimeOverrides: api.updateSessionRuntimeOverrides,
    };
}
