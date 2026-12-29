import { optimizationEnabled } from "../../modules/optimizations.js";

const withRevision = {
    mapBody: (detail, response) => ({
        ...detail,
        revision: response.headers.get("X-Session-Revision") || "",
    }),
};

export function createSessionsApi(deps) {
    const { requestJson } = deps;

    async function requestSessionSummaries() {
        const payload = await requestJson("/api/sessions");
        return Array.isArray(payload) ? payload : [];
    }

    async function requestSessionDetail(sessionName) {
        return await requestJson(`/api/sessions/${encodeURIComponent(sessionName)}`, {}, withRevision);
    }

    async function currentSession() {
        return await requestJson("/api/sessions/current", {}, withRevision);
    }

    async function syncSession(name, revision, count) {
        if (!revision || !optimizationEnabled("sessionSync")) {
            const detail = await requestSessionDetail(name);
            if (!optimizationEnabled("sessionSync")) detail.revision = "";
            return detail;
        }
        const query = new URLSearchParams({ since_revision: revision, message_count: count });
        try {
            const update = await requestJson(
                `/api/sessions/${encodeURIComponent(name)}/sync?${query}`,
                { headers: { "If-None-Match": `"${revision}"` } },
                { notModified: () => ({ mode: "unchanged" }) },
            );
            if (update.mode === "append" && update.message_count !== count + update.history.length) {
                return requestSessionDetail(name);
            }
            return update;
        } catch (error) {
            if (error.status !== 404 && error.status !== 405) throw error;
            return requestSessionDetail(name);
        }
    }

    async function requestSessionRuntimeContext(sessionName) {
        return await requestJson(
            `/api/sessions/${encodeURIComponent(sessionName)}/runtime-context`,
        );
    }

    async function switchCurrentSession(sessionName) {
        return await requestJson("/api/sessions/current", {
            method: "PUT",
            headers: {
                "Content-Type": "application/json",
            },
            body: JSON.stringify({ name: sessionName }),
        }, withRevision);
    }

    async function updateSessionRole(sessionName, roleName) {
        return await requestJson(
            `/api/sessions/${encodeURIComponent(sessionName)}/role`,
            {
                method: "PUT",
                headers: {
                    "Content-Type": "application/json",
                },
                body: JSON.stringify({ role_name: roleName }),
            },
        );
    }

    async function updateSessionRouteMode(sessionName, routeMode) {
        return await requestJson(
            `/api/sessions/${encodeURIComponent(sessionName)}/route-mode`,
            {
                method: "PUT",
                headers: {
                    "Content-Type": "application/json",
                },
                body: JSON.stringify({ route_mode: routeMode }),
            },
        );
    }

    async function updateSessionRuntimeOverrides(sessionName, overrides) {
        return await requestJson(
            `/api/sessions/${encodeURIComponent(sessionName)}/runtime-overrides`,
            {
                method: "PUT",
                headers: {
                    "Content-Type": "application/json",
                },
                body: JSON.stringify(overrides || {}),
            },
        );
    }

    return {
        currentSession,
        syncSession,
        requestSessionDetail: requestSessionDetail,
        requestSessionRuntimeContext: requestSessionRuntimeContext,
        requestSessionSummaries: requestSessionSummaries,
        switchCurrentSession: switchCurrentSession,
        updateSessionRuntimeOverrides: updateSessionRuntimeOverrides,
        updateSessionRole: updateSessionRole,
        updateSessionRouteMode: updateSessionRouteMode,
    };
}
