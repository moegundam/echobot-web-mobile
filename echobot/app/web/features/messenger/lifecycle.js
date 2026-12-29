export function bindMessengerLifecycle({ stopButton, stop, leave, sync, hasDraft }) {
    for (const id of ["messenger-options", "messenger-tools"]) {
        const toggle = document.getElementById(id);
        toggle?.addEventListener("click", () => {
            toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
        });
    }
    stopButton?.addEventListener("click", stop);
    window.addEventListener("beforeunload", event => {
        if (document.documentElement.dataset.accountChanged === "true" || !hasDraft?.()) return;
        event.preventDefault();
        event.returnValue = "";
    });
    window.addEventListener("pagehide", leave);
    window.addEventListener("online", sync);
    document.addEventListener("visibilitychange", () => { if (!document.hidden) sync?.(); });
}
