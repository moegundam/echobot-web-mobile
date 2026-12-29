/** Shared live text for admin forms. Keep a translatable key across language changes. */
export function createPageStatus({ state, output, t, restoreKey = false, trim = false }) {
    function refreshStatus() {
        if (!output) return;
        output.textContent = state.statusRaw || (
            state.statusKey ? t(state.statusKey, state.statusParams || {}) : ""
        );
    }

    function setStatusKey(key, params = {}) {
        state.statusKey = key;
        state.statusParams = params;
        state.statusRaw = "";
        refreshStatus();
    }

    function setRawStatus(message) {
        if (!restoreKey) {
            state.statusKey = "";
            state.statusParams = {};
        }
        const value = String(message || "");
        state.statusRaw = trim ? value.trim() : value;
        refreshStatus();
    }

    return { refreshStatus, setRawStatus, setStatusKey };
}
