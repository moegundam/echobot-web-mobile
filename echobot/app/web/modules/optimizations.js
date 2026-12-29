// Per-browser rollback without migrating data or changing other users' settings.
export function optimizationEnabled(name) {
    try {
        return globalThis.window?.localStorage?.getItem("echobot.performance." + name) !== "off";
    } catch {
        return true;
    }
}
