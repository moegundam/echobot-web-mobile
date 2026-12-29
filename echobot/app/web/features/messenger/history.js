import { createSessionsApi } from "../sessions/api.js";
import { messageContentToText } from "../../modules/content.js";
import { extractStageDirectives } from "./message-stream.js?v=messenger-modular-1";
import { optimizationEnabled } from "../../modules/optimizations.js";

const HISTORY_PAGE_LIMIT = 60;

export function createMessengerHistoryController({ loadButton, requestJson, renderer, appendMessage }) {
    const api = createSessionsApi({ requestJson });
    let sessionName = "";
    let revision = "";
    let serverCount = 0;
    let history = [];
    let before = "";
    let hasMore = false;
    let legacyMode = false;
    let shownStart = 0;
    let requestToken = 0;
    let olderRequest = null;

    async function load(nextSessionName) {
        const name = String(nextSessionName || "").trim();
        if (!name) return;
        const changed = name !== sessionName;
        const token = ++requestToken;
        sessionName = name;
        if (changed) clearForSessionSwitch();
        if (!optimizationEnabled("sessionSync")) await loadLegacy(name, token, renderer.conversationVersion());
        else if (changed || !revision) await loadLatestPage(name, token);
        else await syncExistingPage(name, token);
    }

    async function loadLatestPage(name, token) {
        const version = renderer.conversationVersion();
        try {
            const page = await requestPage(name, "");
            if (!isCurrent(name, token) || version !== renderer.conversationVersion()) return;
            applyLatestPage(page);
        } catch (error) {
            if (supportsLegacyFallback(error)) await loadLegacy(name, token, version);
            else if (isCurrent(name, token)) console.warn("Unable to load messenger history", error);
        }
    }

    async function syncExistingPage(name, token) {
        const version = renderer.conversationVersion();
        try {
            const detail = await api.syncSession(name, revision, serverCount);
            if (!isCurrent(name, token) || version !== renderer.conversationVersion() || detail.mode === "unchanged") return;
            if (detail.mode === "replace") return await loadLatestPage(name, token);
            const received = normalizeHistory(detail.history);
            revision = detail.revision || revision;
            serverCount = Number(detail.message_count ?? serverCount + received.length);
            if (!received.length) return;
            history.push(...received);
            appendRows(received.filter((row) => !renderer.confirmLocalMessage?.(row.role, row.text)));
        } catch (error) {
            if (supportsLegacyFallback(error)) await loadLegacy(name, token, version);
            else if (isCurrent(name, token)) console.warn("Unable to sync messenger history", error);
        }
    }

    async function loadLegacy(name, token, version) {
        try {
            const detail = await api.syncSession(name, revision, serverCount);
            if (!isCurrent(name, token) || version !== renderer.conversationVersion() || detail.mode === "unchanged") return;
            revision = detail.revision || "";
            serverCount = Number(detail.message_count ?? detail.history?.length ?? 0);
            history = normalizeHistory(detail.history);
            before = "";
            hasMore = false;
            legacyMode = true;
            shownStart = Math.max(0, history.length - HISTORY_PAGE_LIMIT);
            renderLatest(history.slice(shownStart));
        } catch (error) {
            if (isCurrent(name, token)) console.warn("Unable to load legacy messenger history", error);
        }
    }

    async function loadOlder() {
        if (legacyMode) {
            const nextStart = Math.max(0, shownStart - HISTORY_PAGE_LIMIT);
            prependRows(history.slice(nextStart, shownStart));
            shownStart = nextStart;
            updateLoadButton();
            return;
        }
        if (!hasMore || !before || olderRequest) return;
        const name = sessionName;
        const cursor = before;
        const token = requestToken;
        olderRequest = requestPage(name, cursor);
        try {
            const page = await olderRequest;
            if (!isCurrent(name, token) || before !== cursor) return;
            const older = normalizeHistory(page.history);
            prependRows(older);
            history.unshift(...older);
            before = String(page.before || "");
            hasMore = Boolean(page.has_more && before);
            updateLoadButton();
        } catch (error) {
            if (error?.status === 409 && isCurrent(name, token)) await loadLatestPage(name, ++requestToken);
            else if (isCurrent(name, token)) console.warn("Unable to load earlier messenger history", error);
        } finally {
            olderRequest = null;
        }
    }

    async function requestPage(name, cursor) {
        const query = new URLSearchParams({ limit: String(HISTORY_PAGE_LIMIT) });
        if (cursor) query.set("before", cursor);
        return await requestJson(`/api/sessions/${encodeURIComponent(name)}/history?${query}`);
    }

    function applyLatestPage(page) {
        history = normalizeHistory(page.history);
        revision = String(page.revision || "");
        serverCount = Number(page.message_count ?? history.length);
        before = String(page.before || "");
        hasMore = Boolean(page.has_more && before);
        legacyMode = false;
        renderLatest(history);
    }

    function renderLatest(rows) {
        renderer.resetConversation();
        appendRows(rows);
        updateLoadButton();
    }

    function prependRows(rows) {
        if (renderer.prependHistory) renderer.prependHistory(rows);
        else for (let index = rows.length - 1; index >= 0; index -= 1) renderer.prependMessage(rows[index].role, rows[index].text);
    }

    function appendRows(rows) {
        if (renderer.appendHistory) renderer.appendHistory(rows);
        else rows.forEach((message) => appendMessage(message.role, message.text));
    }

    function clearForSessionSwitch() {
        history = []; revision = ""; serverCount = 0; before = ""; hasMore = false;
        legacyMode = false; shownStart = 0; olderRequest = null;
        renderer.resetConversation();
        updateLoadButton();
    }

    function updateLoadButton() { if (loadButton) loadButton.hidden = legacyMode ? shownStart <= 0 : !hasMore; }
    function isCurrent(name, token) { return name === sessionName && token === requestToken; }

    loadButton?.addEventListener("click", loadOlder);
    return { load };
}

function supportsLegacyFallback(error) {
    return error?.status === 404 || error?.status === 405;
}

function normalizeHistory(value) {
    if (!Array.isArray(value)) return [];
    return value.filter((message) => message?.role === "user" || message?.role === "assistant")
        .map((message) => ({
            role: message.role,
            text: withoutStageDirectives(message.role, messageContentToText(message.content, { includeImageMarker: true })),
        }));
}

function withoutStageDirectives(role, text) {
    return role === "assistant" ? extractStageDirectives(text).text : text;
}
