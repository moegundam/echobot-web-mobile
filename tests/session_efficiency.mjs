import assert from "node:assert/strict";
import {setTimeout as pause} from "node:timers/promises";
import {createMessengerMessageController} from "../echobot/app/web/features/messenger/message-stream.js";
import {createSessionsApi} from "../echobot/app/web/features/sessions/api.js";
import {requestJson} from "../echobot/app/web/modules/api.js";

const noop = () => {};
async function simulate(mode) {
    const events = [];
    const assistant = {};
    const abort = new AbortController();
    let selected = "a";
    let active = 0;
    const post = async (kind, name, text) => {
        assert.equal(name, "a");
        assert.equal(++active, 1);
        await pause(5);
        active--;
        if (mode === "offline") throw new Error("offline");
        events.push([kind, text]);
    };
    const controller = createMessengerMessageController({
        input: {value:"prompt"}, i18n: {t: value => value}, setStatus:noop,
        setBusy:noop, getBusy:()=>false, getPendingAttachments:()=>[],
        clearPendingAttachments:noop, renderPendingAttachments:noop,
        getAttachmentUploadPromise:noop, currentSessionName:()=>"a",
        selectedSessionName:()=>selected, activeRouteMode:()=>"chat_only",
        getResponseLanguagePayload:()=>({}), getSendToken:()=>1,
        appendMessage:()=>assistant, scrollMessagesIfNearBottom:f=>f(),
        publishStageStreamStart:post.bind(null, "start"),
        publishStageDelta:post.bind(null, "delta"),
        publishStageFinal:post.bind(null, "final"),
        streamChat: async (_, handlers) => {
            for (let i = 0; i < 50; i++) await handlers.onChunk("字");
            assert.equal(assistant.textContent, "字".repeat(50));
            if (mode === "switch") selected = "b";
            if (mode === "cancel") abort.abort();
            await handlers.onDone({response:"[emotion:happy]答案"});
        },
    });
    await controller.submitMessage(abort, 1);
    await pause(75);
    if (["switch", "cancel"].includes(mode)) {
        assert.equal(events.filter(([kind]) => kind !== "start").length, 0);
        return;
    }
    assert.equal(assistant.textContent, "答案");
    if (mode === "offline") return;
    assert.deepEqual(events.map(e=>e[0]), ["start", "delta", "final"]);
    assert.equal(events[1][1], "字".repeat(50));
    assert.equal(events[2][1].emotion, "happy");
    assert.equal(events[2][1].text, "答案");
}
for (const mode of ["normal", "switch", "cancel", "offline"]) await simulate(mode);
const api = createSessionsApi({requestJson});
globalThis.fetch = async (url, options) => {
    assert.match(url, /\/sync\?since_revision=rev&message_count=3/);
    assert.equal(options.headers["If-None-Match"], '"rev"');
    return new Response(null, {status:304});
};
assert.equal((await api.syncSession("demo", "rev", 3)).mode, "unchanged");

const { normalizeRouteMode } = await import("../echobot/app/web/features/sessions/route-mode.js");
for (const value of [null, "", "unsupported"]) {
    assert.equal(normalizeRouteMode(value), "auto");
    assert.equal(normalizeRouteMode(value, "chat_only"), "chat_only");
}
for (const value of [" Agent ", "FORCE_AGENT"]) {
    assert.equal(normalizeRouteMode(value, "chat_only"), "force_agent");
}
assert.equal(normalizeRouteMode("auto", "chat_only"), "auto");
const { sessionPage } = await import("../echobot/app/web/features/sessions/list.js");
const sessions = Array.from({length:111}, (_, index) => ({
    name: "demo-" + index, updated_at:new Date(1000*index).toISOString(),
    role_name: index < 2 ? "Nova" : "Echo", route_mode:index % 2 ? "force_agent":"auto",
}));
assert.equal(sessionPage(sessions, {}).items[0].name, "demo-110");
assert.equal(sessionPage(sessions, {page:2}).items.length, 50);
assert.deepEqual(sessionPage(sessions, {query:"nova", mode:"force_agent", page:3}).items, [sessions[1]]);
assert.equal(sessionPage(sessions, {page:100}).items.length, 11);
assert.equal(sessionPage(sessions, {query:"missing"}).total, 0);
assert.equal(sessions[0].name, "demo-0");

// A slow stage must never create parallel posts or delay local chunk handling.
const {stageDelivery} = await import("../echobot/app/web/features/messenger/stage-delivery.js");
const sequence = [];
let release;
const started = new Promise(resolve => { release = resolve; });
const slow = stageDelivery({
    start: () => started, signal: new AbortController().signal, current: () => true,
    delta: async text => sequence.push(text), final: async text => sequence.push(text),
});
await slow.begin();
slow.write("A");
await pause(75);
slow.write("B");
assert.deepEqual(sequence, []);
release();
await slow.finish("complete");
slow.cancel();
assert.deepEqual(sequence, ["AB", "complete"]);

// The local rollback switches must still speak the old wire protocol.
globalThis.window = {localStorage: {getItem: () => "off"}};
const original = stageDelivery({
    start:noop, signal:new AbortController().signal, current:()=>true,
    delta:async text=>sequence.push(text), final:noop,
});
await original.begin();
await original.write("C");
await original.write("D");
await original.finish("CD");
original.cancel();
assert.deepEqual(sequence.slice(-2), ["C", "D"]);
globalThis.fetch = async url => {
    assert.equal(url, "/api/sessions/demo");
    return Response.json({name:"demo", history:[]});
};
assert.deepEqual((await api.syncSession("demo", "old", 3)).history, []);
