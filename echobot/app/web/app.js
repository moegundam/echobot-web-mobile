import {
    cancelChatJob,
    deleteAttachment,
    requestChatJob,
    requestChatJobTrace,
    requestChatStream,
    requestJson,
    responseToError,
    uploadChatFile,
    uploadChatImage,
} from "./modules/api.js";
import { wireAppEvents } from "./bootstrap/wire-events.js?v=session-runtime-p1-4-privacy-p4-1";
import { createUiStatusController } from "./bootstrap/ui-status.js?v=site-public-6";
import { DOM } from "./core/dom.js";
import { appState, audioState, roleState, sessionState } from "./core/store.js";
import { applyAccessContext } from "./features/access.js";
import { createAsrModule } from "./features/asr.js?v=session-runtime-p1-2";
import { createChatModule } from "./features/chat/index.js?v=response-language-2";
import { createLayoutModule } from "./features/layout/index.js?v=console-layout-7";
import { initMobileConsoleWorkspace } from "./features/layout/mobile-workspace.js?v=mobile-workspace-3";
import { createLive2DModule } from "./features/live2d/index.js?v=session-runtime-p1-2";
import { createMemoryModule } from "./features/memory.js?v=memory-v2-2";
import { createRolesModule } from "./features/roles.js?v=session-runtime-p1-2";
import { createRuntimeEditsController } from "./features/runtime-edits.js?v=session-runtime-p1-3";
import { createSessionsModule } from "./features/sessions.js?v=session-runtime-p1-3";
import { createTtsModule } from "./features/tts.js?v=session-runtime-p1-3";
import { initShellDisplayMode } from "./shell-display-mode.js?v=display-menu-1";
import { initShellI18n } from "./shell-i18n.js?v=session-runtime-p1-3&uiux=3";
import {
    MODEL_PROFILE_UPDATE_STORAGE_KEY,
    activeModelProfileFromConfig,
    applyModelProfileToLocalPreferences,
    modelProfileScopeFromConfig,
} from "./model-profile-runtime.js?v=model-profile-2";
import {
    addMessage,
    addSystemMessage,
    announceAssistantMessage,
    clearMessages,
    configureMessageI18n,
    initializeMessageInteractions,
    refreshMessagesLocalizedText,
    removeMessage,
    updateMessage,
} from "./modules/messages.js?v=site-public-7";
import { createTraceModule } from "./modules/traces.js?v=site-public-6";
import {
    clamp,
    delay,
    formatTimestamp,
    normalizeSessionName,
    roundTo,
    smoothValue,
} from "./modules/utils.js";

const status = createUiStatusController();
let currentActiveModelProfile = null;
let currentConsoleModelProfiles = [];
let modelProfileSearchQuery = "";
let runtimeEdits = null;
const shellMode = window.location.pathname === "/console" ? "console" : "web";
const i18n = initShellI18n({
    onChange: () => {
        displayMode.refresh();
        layout?.refreshSidebarLabels?.();
        layout?.refreshLocalizedText?.();
        live2d?.refreshLocalizedText?.();
        memory?.refreshLocalizedText?.();
        tts?.refreshLocalizedText?.();
        asr?.refreshLocalizedText?.();
        sessions?.refreshLocalizedText?.();
        roles?.refreshLocalizedText?.();
        traces?.refreshLocalizedText?.();
        chat?.refreshLocalizedText?.();
        refreshMessagesLocalizedText();
        status.refreshLocalizedText?.(i18n.t);
        runtimeEdits?.refreshLocalizedText();
        applyAccessContext(appState.config, i18n.t);
        renderActiveModelProfile(currentActiveModelProfile);
    },
});
configureMessageI18n({ t: i18n.t });
const displayMode = initShellDisplayMode({ t: i18n.t });
runtimeEdits = createRuntimeEditsController({ t: i18n.t });
let currentModelProfileScope = "";
window.addEventListener("storage", (event) => {
    if (event.key === MODEL_PROFILE_UPDATE_STORAGE_KEY) {
        const eventScope = parseModelProfileUpdateScope(event.newValue);
        if (
            eventScope
            && currentModelProfileScope
            && eventScope !== currentModelProfileScope
        ) {
            return;
        }
        window.location.reload();
    }
});
const layout = createLayoutModule({
    addMessage,
    formatTimestamp,
    t: i18n.t,
    requestJson,
    setRunStatus: status.setRunStatus,
});
const live2d = createLive2DModule({
    clamp,
    requestJson,
    roundTo,
    responseToError,
    setRunStatus: status.setRunStatus,
    t: i18n.t,
});
const tts = createTtsModule({
    addMessage,
    applyMouthValue: live2d.applyMouthValue,
    clamp,
    requestJson,
    responseToError,
    setConnectionState: status.setConnectionState,
    setRunStatus: status.setRunStatus,
    smoothValue,
    t: i18n.t,
});
const asr = createAsrModule({
    addSystemMessage,
    clamp,
    delay,
    ensureAudioContextReady: tts.ensureAudioContextReady,
    requestJson,
    responseToError,
    setRunStatus: status.setRunStatus,
    stopSpeechPlayback: tts.stopSpeechPlayback,
    t: i18n.t,
});

tts.bindHooks({
    syncAlwaysListenPauseState: asr.syncAlwaysListenPauseState,
    updateVoiceInputControls: asr.updateVoiceInputControls,
});

const sessions = createSessionsModule({
    addMessage,
    addSystemMessage,
    announceAssistantMessage,
    clearMessages,
    formatTimestamp,
    normalizeSessionName,
    requestJson,
    speakText: tts.speakText,
    setRunStatus: status.setRunStatus,
    stopSpeechPlayback: tts.stopSpeechPlayback,
    t: i18n.t,
});
const memory = createMemoryModule({
    getSessionName: () => sessionState.currentSessionName,
    requestJson,
    setRunStatus: status.setRunStatus,
    t: i18n.t,
});
const roles = createRolesModule({
    addMessage,
    getModelProfilesPayload: () => appState.config && appState.config.model_profiles || null,
    normalizeSessionName,
    requestJson,
    setRunStatus: status.setRunStatus,
    selectRuntimeProfile: selectConsoleModelProfile,
    t: i18n.t,
});
const traces = createTraceModule({ t: i18n.t });
const chat = createChatModule({
    addMessage,
    announceAssistantMessage,
    applySessionSummaries: sessions.applySessionSummaries,
    cancelChatJob,
    createSpeechSession: tts.createSpeechSession,
    drainVoicePromptQueue: asr.drainVoicePromptQueue,
    deleteAttachment,
    ensureAudioContextReady: tts.ensureAudioContextReady,
    finalizeSpeechSession: tts.finalizeSpeechSession,
    getUiLanguage: () => i18n.language,
    normalizeSessionName,
    queueSpeechSessionText: tts.queueSpeechSessionText,
    removeMessage,
    requestChatJob,
    requestChatJobTrace,
    requestChatStream,
    requestSessionSummaries: sessions.requestSessionSummaries,
    resetTracePanel: traces.resetTracePanel,
    setActiveBackgroundJob: status.setActiveBackgroundJob,
    setChatBusy: status.setChatBusy,
    setRunStatus: status.setRunStatus,
    speakText: tts.speakText,
    startTracePanel: traces.startTracePanel,
    stopSpeechPlayback: tts.stopSpeechPlayback,
    syncCurrentSessionFromServer: sessions.syncCurrentSessionFromServer,
    uploadChatFile,
    uploadChatImage,
    applyTracePayload: traces.applyTracePayload,
    updateMessage,
});

status.bindFeatures({
    asr,
    chat,
    roles,
    sessions,
});

sessions.bindRoleHooks({
    syncRolePanelForCurrentSession: roles.syncRolePanelForCurrentSession,
});
sessions.bindRuntimeHooks({
    applyRuntimeContext: applyConsoleRuntimeContext,
    beforeSessionSwitch: asr.stopVoiceInputForSessionSwitch,
    confirmDiscardChanges: runtimeEdits.confirmDiscardChanges,
    markApplied: runtimeEdits.markApplied,
    markRuntimeDirty: runtimeEdits.markRuntimeDirty,
    afterSessionChange: memory.afterSessionChange,
});
roles.bindSessionHooks({
    markRuntimeDirty: runtimeEdits.markRuntimeDirty,
    refreshSessionSettings: sessions.refreshSessionSettings,
});

document.addEventListener("DOMContentLoaded", initializePage);

async function initializePage() {
    document.documentElement.dataset.shellMode = shellMode;
    document.body.dataset.shellMode = shellMode;
    layout.ensureSidebarToggleButtons();
    layout.initializeLive2DDrawer();
    layout.initializePageSplit();
    initializeModelProfileControls();
    initializeConsoleSaveControls();
    runtimeEdits.initialize();
    memory.initialize();
    initializeMessageInteractions();
    wireAppEvents({
        asr,
        chat,
        layout,
        live2d,
        roles,
        runtimeEdits,
        sessions,
        status,
        t: i18n.t,
        tts,
    });

    layout.restoreSettingsPanelState();
    layout.restoreCronPanelState();
    layout.restoreHeartbeatPanelState();
    layout.restoreLive2DPanelState();
    layout.restoreRuntimePanelState();
    layout.restoreStageBackgroundPanelState();
    layout.restoreStageEffectsPanelState();
    layout.handleSettingsPanelToggle();
    initMobileConsoleWorkspace({
        onViewChange: handleMobileWorkspaceViewChange,
    });
    live2d.setStageMessage(i18n.t("console.live2dLoading"));
    addSystemMessage(i18n.t("console.status.connecting"));

    try {
        const config = await requestJson("/api/web/config");
        currentModelProfileScope = modelProfileScopeFromConfig(config);
        const activeModelProfile = activeModelProfileFromConfig(config);
        currentActiveModelProfile = activeModelProfile;
        appState.config = config;
        applyAccessContext(config, i18n.t);
        applyModelProfileToLocalPreferences(activeModelProfile);
        renderActiveModelProfile(activeModelProfile);
        layout.applyRuntimeConfig(config.runtime);
        const activeLive2DConfig = live2d.applyConfigToUI(config);

        live2d.initializePixiApplication();
        const live2dLoadPromise = live2d.loadLive2DModel(activeLive2DConfig);
        live2d.renderLive2DControls(activeLive2DConfig);
        await live2dLoadPromise;
        live2d.renderLive2DControls(appState.config.live2d);
        layout.restoreSessionSidebarState();
        layout.restoreRoleSidebarState();
        await sessions.initializeSessionPanel(config.session_name);
        applyAccessContext(config, i18n.t);
        await roles.initializeRolePanel();
        await tts.loadTtsOptions(config.tts);
        asr.applyAsrStatus(config.asr);
        asr.startAsrStatusPolling();
        traces.resetTracePanel();

        status.setConnectionState("ready", i18n.t("console.status.ready"), "console.status.ready");
        status.setRunStatus(i18n.t("console.ready"), "console.ready");
        status.setActiveBackgroundJob("");
    } catch (error) {
        console.error(error);
        status.setConnectionState("error", i18n.t("console.status.error"), "console.status.error");
        status.setRunStatus(error.message || i18n.t("console.status.error"));
        live2d.setStageMessage(error.message || i18n.t("console.status.error"));
        addSystemMessage(`${i18n.t("console.status.error")}: ${error.message || error}`);
    }
}

function handleMobileWorkspaceViewChange(view) {
    if (view !== "stage") {
        layout.setLive2DDrawerOpen(false, { restoreFocus: false });
    }
    if (view !== "operations") {
        layout.setSessionSidebarOpen(false, { restoreFocus: false });
        layout.setRoleSidebarOpen(false, { restoreFocus: false });
    }
}

async function syncModelProfileFromServer() {
    const config = await requestJson("/api/web/config");
    currentModelProfileScope = modelProfileScopeFromConfig(config);
    const activeModelProfile = activeModelProfileFromConfig(config);
    currentActiveModelProfile = activeModelProfile;
    appState.config = {
        ...(appState.config || {}),
        ...config,
    };
    applyAccessContext(appState.config, i18n.t);
    applyModelProfileToLocalPreferences(activeModelProfile);
    renderActiveModelProfile(activeModelProfile);
    sessions.refreshSessionSettings?.();
    await refreshConsoleControlsFromConfig(config);
    return activeModelProfile;
}

async function refreshConsoleControlsFromConfig(config) {
    if (!config) {
        return;
    }
    try {
        const activeLive2DConfig = live2d.applyConfigToUI(config);
        live2d.renderLive2DControls(activeLive2DConfig);
        await live2d.loadLive2DModel(activeLive2DConfig);
        live2d.renderLive2DControls(appState.config && appState.config.live2d);
    } catch (error) {
        console.error(error);
        status.setRunStatus(error.message || i18n.t("console.live2dModelLoadFailed"));
    }
    await tts.loadTtsOptions(config.tts);
    asr.applyAsrStatus(config.asr);
}

function initializeModelProfileControls() {
    const select = document.getElementById("model-profile-select");
    const search = document.getElementById("model-profile-search");
    if (!select || select.dataset.bound === "true") {
        return;
    }
    select.dataset.bound = "true";
    select.addEventListener("change", () => {
        void selectConsoleModelProfile(select.value).then(() => {
            runtimeEdits.markRuntimeDirty();
        });
    });
    if (search && search.dataset.bound !== "true") {
        search.dataset.bound = "true";
        search.addEventListener("input", () => {
            modelProfileSearchQuery = String(search.value || "").trim();
            renderModelProfileSelectOptions(
                select,
                currentConsoleModelProfiles,
                currentConsoleModelProfileId(),
                modelProfileSearchQuery,
            );
        });
    }
}

function initializeConsoleSaveControls() {
    if (DOM.sessionSettingsSaveButton && DOM.sessionSettingsSaveButton.dataset.bound !== "true") {
        DOM.sessionSettingsSaveButton.dataset.bound = "true";
        DOM.sessionSettingsSaveButton.addEventListener("click", () => {
            void applyConsoleRuntimeForCurrentSession();
        });
    }
    if (DOM.stageBackgroundApplyButton && DOM.stageBackgroundApplyButton.dataset.bound !== "true") {
        DOM.stageBackgroundApplyButton.dataset.bound = "true";
        DOM.stageBackgroundApplyButton.addEventListener("click", () => {
            void applyConsoleRuntimeForCurrentSession({
                statusKey: "console.applyingBackgroundToStage",
                successKey: "console.backgroundAppliedToStage",
                failureKey: "console.applyBackgroundToStageFailed",
            });
        });
    }
}

async function applyConsoleRuntimeForCurrentSession(options = {}) {
    const statusKey = options.statusKey || "console.applyingToStage";
    const successKey = options.successKey || "console.appliedToStage";
    const failureKey = options.failureKey || "console.applyToStageFailed";
    const sessionName = normalizeSessionName(
        sessionState.currentSessionName
        || (appState.config && appState.config.session_name)
        || "default",
    );
    const profileId = currentConsoleModelProfileId();
    if (!profileId) {
        status.setRunStatus(
            i18n.t("console.applyToStageNoProfile"),
            "console.applyToStageNoProfile",
        );
        return;
    }

    setConsoleSaveBusy(true);
    status.setRunStatus(
        i18n.t(statusKey),
        statusKey,
    );

    try {
        await sessions.updateSessionRuntimeOverrides(sessionName, {
            role_name: roleState.currentRoleName,
            route_mode: appState.config?.access?.can_use_agent
                ? sessionState.currentRouteMode
                : "chat_only",
            model_profile_id: profileId,
            llm_model_id: profileId,
            ...buildConsoleRuntimeOverride(),
        });
        await publishStageRuntimeRefresh(sessionName);
        runtimeEdits.markApplied();
        status.setRunStatus(
            i18n.t(successKey, { session: sessionName }),
            successKey,
            { session: sessionName },
        );
    } catch (error) {
        console.error(error);
        status.setRunStatus(error.message || i18n.t(failureKey));
    } finally {
        setConsoleSaveBusy(false);
    }
}

async function applyConsoleRuntimeContext(context) {
    if (DOM.sessionPrivacyModeCheckbox) {
        DOM.sessionPrivacyModeCheckbox.checked = Boolean(context?.privacy_mode);
    }
    const character = context && context.character && typeof context.character === "object"
        ? context.character
        : {};
    const llmModel = context && context.llm_model && typeof context.llm_model === "object"
        ? context.llm_model
        : {};
    const profileId = String(
        character.effective_model_profile_id
        || character.model_profile_id
        || llmModel.id
        || "",
    ).trim();
    const profile = findConsoleModelProfile(profileId);
    if (profile) {
        currentActiveModelProfile = profile;
        if (appState.config && appState.config.model_profiles) {
            appState.config.model_profiles.active_profile_id = profileId;
        }
        applyModelProfileToLocalPreferences(profile);
        renderActiveModelProfile(profile);
    }

    await tts.applyRuntimeVoiceProfile(context && context.voice_profile);
    asr.applyRuntimeVoiceProfile(context && context.voice_profile);

    const live2dModel = context && context.live2d_model && typeof context.live2d_model === "object"
        ? context.live2d_model
        : {};
    const selectionKey = String(live2dModel.selection_key || "").trim();
    if (selectionKey && selectionKey !== String(DOM.modelSelect?.value || "").trim()) {
        await live2d.handleLive2DModelChange(selectionKey);
    }

    const stage = context && context.stage && typeof context.stage === "object"
        ? context.stage
        : {};
    if (stage.background) {
        live2d.applyStageBackgroundRuntimeOverride(stage.background);
    } else if (appState.config && appState.config.stage) {
        live2d.applyStageBackgroundByKey(
            appState.config.stage,
            appState.config.stage.default_background_key,
        );
    }
}

function currentConsoleModelProfileId() {
    const selectValue = String(document.getElementById("model-profile-select")?.value || "").trim();
    if (selectValue) {
        return selectValue;
    }
    const activeProfileId = String(
        appState.config
        && appState.config.model_profiles
        && appState.config.model_profiles.active_profile_id
        || "",
    ).trim();
    if (activeProfileId) {
        return activeProfileId;
    }
    return String(currentActiveModelProfile && currentActiveModelProfile.profile_id || "").trim();
}

function buildConsoleRuntimeOverride() {
    const override = {
        privacy_mode: Boolean(DOM.sessionPrivacyModeCheckbox?.checked),
    };
    const ttsProvider = String(DOM.ttsProviderSelect?.value || audioState.selectedTtsProvider || "").trim();
    const ttsVoice = String(DOM.voiceSelect?.value || audioState.selectedVoice || "").trim();
    if (ttsProvider || ttsVoice) {
        override.tts = {};
        if (ttsProvider) {
            override.tts.provider = ttsProvider;
        }
        if (ttsVoice) {
            override.tts.voice = ttsVoice;
        }
    }

    const asrProvider = String(DOM.asrProviderSelect?.value || "").trim();
    if (asrProvider) {
        override.asr = {
            provider: asrProvider,
        };
    }

    const live2dSelectionKey = String(DOM.modelSelect?.value || "").trim();
    if (live2dSelectionKey) {
        override.live2d = {
            selection_key: live2dSelectionKey,
        };
    }
    const stageBackground = live2d.currentStageBackgroundOverride?.();
    if (stageBackground) {
        override.stage = {
            background: stageBackground,
        };
    }
    return override;
}

async function publishStageRuntimeRefresh(sessionName) {
    try {
        await requestJson("/api/stage/events", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
            },
            body: JSON.stringify({
                kind: "character_state",
                session_name: sessionName,
                source: "console",
                metadata: {
                    reason: "runtime_overrides_applied",
                },
            }),
        });
    } catch (error) {
        console.warn("Unable to publish stage runtime refresh event", error);
    }
}

function setConsoleSaveBusy(isBusy) {
    if (DOM.sessionSettingsSaveButton) {
        DOM.sessionSettingsSaveButton.disabled = Boolean(isBusy);
    }
    if (DOM.stageBackgroundApplyButton) {
        DOM.stageBackgroundApplyButton.disabled = Boolean(isBusy);
    }
}

async function selectConsoleModelProfile(profileId) {
    const nextProfileId = String(profileId || "").trim();
    const currentProfileId = String(
        (currentActiveModelProfile && currentActiveModelProfile.profile_id) || "",
    ).trim();
    if (!nextProfileId || nextProfileId === currentProfileId) {
        renderActiveModelProfile(currentActiveModelProfile);
        return;
    }

    const select = document.getElementById("model-profile-select");
    if (select) {
        select.disabled = true;
    }
    status.setRunStatus(
        i18n.t("console.modelProfileSwitching"),
        "console.modelProfileSwitching",
    );

    try {
        const nextProfile = findConsoleModelProfile(nextProfileId);
        if (!nextProfile) {
            throw new Error(i18n.t("console.roleModelProfileMissing", { profile: nextProfileId }));
        }
        const payload = {
            ...((appState.config && appState.config.model_profiles) || {}),
            active_profile_id: nextProfileId,
        };
        appState.config = {
            ...(appState.config || {}),
            model_profiles: payload,
        };
        const activeProfile = nextProfile;
        currentActiveModelProfile = activeProfile;
        applyModelProfileToLocalPreferences(activeProfile);
        renderActiveModelProfile(activeProfile);
        await refreshConsoleControlsFromConfig(appState.config);
        const profileLabel = modelProfileOptionLabel(activeProfile);
        status.setRunStatus(
            i18n.t("console.modelProfileSwitched", { profile: profileLabel }),
            "console.modelProfileSwitched",
            { profile: profileLabel },
        );
    } catch (error) {
        console.error(error);
        renderActiveModelProfile(currentActiveModelProfile);
        status.setRunStatus(error.message || i18n.t("console.modelProfileSwitchFailed"));
    } finally {
        if (select) {
            select.disabled = false;
        }
    }
}

function findConsoleModelProfile(profileId) {
    const normalizedProfileId = String(profileId || "").trim();
    const profiles = appState.config
        && appState.config.model_profiles
        && Array.isArray(appState.config.model_profiles.profiles)
        ? appState.config.model_profiles.profiles
        : [];
    return profiles.find((item) => {
        return item && String(item.profile_id || "").trim() === normalizedProfileId;
    }) || null;
}

function parseModelProfileUpdateScope(value) {
    try {
        const payload = JSON.parse(String(value || "{}"));
        return String(payload.scope || "").trim();
    } catch (_error) {
        return "";
    }
}

function renderActiveModelProfile(profile) {
    const badge = document.getElementById("model-profile-badge");
    const select = document.getElementById("model-profile-select");
    const search = document.getElementById("model-profile-search");
    const searchLabel = document.getElementById("model-profile-search-label");
    const link = document.getElementById("model-profile-link");
    if (!badge) {
        return;
    }

    const payload = (appState.config && appState.config.model_profiles) || {};
    const profiles = Array.isArray(payload.profiles) ? [...payload.profiles] : [];
    const activeProfileId = String(
        payload.active_profile_id || (profile && profile.profile_id) || "",
    ).trim();
    if (!profile && activeProfileId) {
        profile = profiles.find((item) => item && item.profile_id === activeProfileId) || null;
    }
    if (profile && !profiles.some((item) => item && item.profile_id === profile.profile_id)) {
        profiles.push(profile);
    }
    currentConsoleModelProfiles = profiles;

    if (!profile && profiles.length === 0) {
        badge.hidden = true;
        return;
    }

    if (searchLabel) {
        searchLabel.hidden = profiles.length < 6;
    }
    if (search && profiles.length < 6) {
        search.value = "";
        modelProfileSearchQuery = "";
    }
    renderModelProfileSelectOptions(
        select,
        profiles,
        activeProfileId,
        modelProfileSearchQuery,
    );
    if (link) {
        link.textContent = i18n.t("console.modelProfileManage");
    }
    badge.hidden = false;
    sessions.refreshSessionSettings?.();
}

function renderModelProfileSelectOptions(select, profiles, activeProfileId, searchQuery = "") {
    if (!select) {
        return;
    }
    const selectedProfileId = String(activeProfileId || "").trim();
    const currentValue = selectedProfileId || select.value;
    const normalizedQuery = normalizeSearchText(searchQuery);
    const filteredProfiles = normalizedQuery
        ? profiles.filter((profile) => modelProfileSearchText(profile).includes(normalizedQuery))
        : profiles;
    const activeProfile = profiles.find((profile) => (
        profile && String(profile.profile_id || "").trim() === currentValue
    ));
    if (
        activeProfile
        && !filteredProfiles.some((profile) => profile === activeProfile)
    ) {
        filteredProfiles.unshift(activeProfile);
    }
    select.replaceChildren();
    for (const profile of filteredProfiles) {
        if (!profile || !profile.profile_id) {
            continue;
        }
        const option = document.createElement("option");
        option.value = String(profile.profile_id);
        option.textContent = modelProfileOptionLabel(profile);
        select.appendChild(option);
    }
    if (select.options.length === 0) {
        const option = document.createElement("option");
        option.value = "";
        option.disabled = true;
        option.textContent = i18n.t("console.modelProfileNoMatches");
        select.appendChild(option);
    }
    if (currentValue && [...select.options].some((option) => option.value === currentValue)) {
        select.value = currentValue;
    }
}

function modelProfileSearchText(profile) {
    const chat = profile && typeof profile.chat === "object" ? profile.chat : {};
    return normalizeSearchText([
        profile && profile.profile_id,
        profile && profile.label,
        chat.provider,
        chat.model,
        chat.base_url,
    ].filter(Boolean).join(" "));
}

function normalizeSearchText(value) {
    return String(value || "").trim().toLocaleLowerCase();
}

function modelProfileOptionLabel(profile) {
    if (!profile) {
        return i18n.t("models.defaultProfile");
    }
    const profileId = String(profile.profile_id || "").trim();
    const code = profileId ? profileId.toUpperCase() : "";
    const label = String(profile.label || code || i18n.t("models.defaultProfile")).trim();
    return code ? `${code} · ${label}` : label;
}
