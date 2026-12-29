import { normalizeRouteMode } from "./route-mode.js";

export function adminSessionQuery({ query = "", mode = "", page = 1, pageSize = 50 }) {
    const params = new URLSearchParams();
    const normalizedQuery = String(query).trim();
    const normalizedMode = normalizeRouteMode(mode);
    if (normalizedQuery) params.set("q", normalizedQuery.slice(0, 100));
    if (mode && normalizedMode) params.set("mode", normalizedMode);
    params.set("page", String(Math.max(1, Number.parseInt(page, 10) || 1)));
    params.set("page_size", String(pageSize));
    return params;
}

export function sessionPage(sessions, { query = "", mode = "", page = 1, size = 50 }) {
    const needle = query.trim().toLowerCase();
    const matches = sessions.filter(session => {
        if (mode && normalizeRouteMode(session.route_mode) !== mode) return false;
        return !needle || [session.name, session.role_name, session.channel_type, session.channel_integration_id]
            .some(value => String(value || "").toLowerCase().includes(needle));
    });
    matches.sort((a, b) => (Date.parse(b.updated_at) || 0) - (Date.parse(a.updated_at) || 0));
    const total = matches.length;
    const pages = Math.max(1, Math.ceil(total / size));
    const current = Math.min(Math.max(page, 1), pages);
    const items = matches.slice((current - 1) * size, current * size);
    return { total, pages, current, items };
}
