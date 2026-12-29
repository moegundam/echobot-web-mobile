// Use browser-managed installation. Private requests never enter a worker cache.
if (window.isSecureContext && "serviceWorker" in navigator) {
    window.addEventListener("load", async () => {
        try {
            await navigator.serviceWorker.register("/echobot-sw.js", { scope: "/", updateViaCache: "none" });
        } catch {
            // The ordinary web interface remains available in restricted environments.
        }
    }, { once: true });
}
