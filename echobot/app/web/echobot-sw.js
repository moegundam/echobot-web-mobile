// Handle connection failures on application pages only. Never persist responses,
// intercept APIs or replay messages. HTTP denials are forwarded without alteration.
self.addEventListener("activate", event => event.waitUntil(self.clients.claim()));

self.addEventListener("fetch", event => {
    const { request } = event;
    if (request.method !== "GET" || request.mode !== "navigate") return;
    const url = new URL(request.url);
    if (url.origin !== self.location.origin) return;
    if (!/^\/(?:messenger|console|stage|web|admin(?:\/[a-z-]+)?)\/?$/.test(url.pathname)) return;
    event.respondWith(fetch(request).catch(offlinePage));
});

function offlinePage() {
    const language = self.navigator.language || "en";
    const [heading, detail, retry] = /^zh-(CN|Hans|SG)/i.test(language)
        ? ["当前离线", "重新连接后打开 EchoBot。不会自动重发消息。", "重新连接"]
        : /^zh/i.test(language)
            ? ["目前離線", "恢復連線後再開啟 EchoBot。訊息不會自動重送。", "重新連線"]
            : ["You're offline", "Reconnect to open EchoBot. Messages are never resent automatically.", "Retry"];
    return new Response(`<!doctype html><html><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>EchoBot</title><style>
        body{font:1rem/1.6 system-ui,sans-serif;background:#f4f7f7;color:#20282d;margin:0}
        main{max-width:28rem;margin:18vh auto;padding:24px}strong{color:#115e59}
        a{display:inline-block;background:#0f766e;color:white;text-decoration:none;padding:12px 20px;border-radius:8px}
        </style></head><body><main id="echobot-offline"><strong>EchoBot</strong>
        <h1>${heading}</h1><p>${detail}</p><a id="offline-retry" href="">${retry}</a></main></body></html>`,
    { status: 503, headers: {
        "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'",
    } });
}
