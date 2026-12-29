import assert from "node:assert/strict";
import { stageDelivery } from "../echobot/app/web/features/messenger/stage-delivery.js";
import { createStageEventController } from "../echobot/app/web/features/stage/events.js";
import { createMessengerHistoryController } from "../echobot/app/web/features/messenger/history.js";

let releaseStart;
const pendingStart = new Promise((resolve) => { releaseStart = resolve; });
const signalController = new AbortController();
const sent = [];
const delivery = stageDelivery({
    signal: signalController.signal,
    current: () => true,
    start: () => pendingStart,
    delta: (value) => sent.push(["delta", value]),
    final: (value) => sent.push(["final", value.text]),
});
const begin = delivery.begin();
delivery.write("late preview");
delivery.cancel();
releaseStart();
await begin;
await delivery.finish({ text: "late final" });
assert.deepEqual(sent, []);

class FakeEventSource {
    constructor() { this.listeners = new Map(); FakeEventSource.current = this; }
    addEventListener(type, listener) { this.listeners.set(type, listener); }
    close() { this.closed = true; }
    emit(type, payload) { this.listeners.get(type)?.({ data: JSON.stringify(payload), lastEventId: payload.event_id }); }
}
globalThis.window = { EventSource: FakeEventSource };
globalThis.EventSource = FakeEventSource;
const subtitles = [];
const spoken = [];
const events = createStageEventController({
    getSessionName: () => "default", setStatus: () => {}, appendSubtitle: () => {},
    setSubtitle: (text) => subtitles.push(text), announceSubtitle: () => {},
    applyVisualState: () => {}, refreshStageContext: () => {}, playTts: async (text) => spoken.push(text),
});
events.init();
const finalEvent = { event_id: "once", text: "answer" };
FakeEventSource.current.emit("assistant_final", finalEvent);
FakeEventSource.current.emit("assistant_final", finalEvent);
await Promise.resolve();
assert.deepEqual(subtitles, ["answer"]);
assert.deepEqual(spoken, ["answer"]);

const rendered = [];
const historyButton = { hidden: true, addEventListener(_type, listener) { this.click = listener; } };
let historyVersion = 0;
const history = createMessengerHistoryController({
    loadButton: historyButton,
    requestJson: async (url) => url.includes("before=first")
        ? { history: [{ role: "assistant", content: "0" }], has_more: false, before: "" }
        : { history: Array.from({ length: 60 }, (_, index) => ({ role: "assistant", content: String(index + 1) })), has_more: true, before: "first" },
    renderer: {
        conversationVersion: () => historyVersion,
        resetConversation: () => { rendered.length = 0; historyVersion += 1; },
        prependMessage: (_role, text) => rendered.unshift(text),
    },
    appendMessage: (_role, text) => { rendered.push(text); historyVersion += 1; },
});
await history.load("default");
assert.equal(rendered.length, 60);
assert.equal(historyButton.hidden, false);
await historyButton.click();
assert.equal(rendered.length, 61);
assert.equal(historyButton.hidden, true);

const resolveLate = [];
let resetCount = 0;
const late = createMessengerHistoryController({
    requestJson: () => new Promise((resolve) => { resolveLate.push(resolve); }),
    renderer: { conversationVersion: () => historyVersion, resetConversation: () => { resetCount += 1; }, prependMessage: () => {} },
    appendMessage: () => {},
});
const pendingLoad = late.load("first");
void late.load("second");
resolveLate[0]({ history: [] });
await pendingLoad;
assert.equal(resetCount, 2);
console.log("mobile stage controls passed");

const { createMessengerMessageController } = await import("../echobot/app/web/features/messenger/message-stream.js");
let generation = 1;
let uploadResolve;
const pendingUpload = new Promise(resolve => { uploadResolve = resolve; });
const prompt = {value:"retain my draft"};
let postCount = 0;
const controller = createMessengerMessageController({
    input:prompt, getBusy:()=>false, setBusy:()=>{}, getSendToken:()=>generation,
    getAttachmentUploadPromise:()=>pendingUpload, getPendingAttachments:()=>[],
    currentSessionName:()=>"demo", selectedSessionName:()=>"demo", clearPendingAttachments:()=>{},
    renderPendingAttachments:()=>{}, appendMessage:()=>({}), setStatus:()=>{},
    publishStageStreamStart:()=>{}, streamChat:()=>{postCount++;}, getResponseLanguagePayload:()=>({}),
    activeRouteMode:()=>"chat_only",
});
const abort = new AbortController();
const sending = controller.submitMessage(abort, generation);
abort.abort();
generation++;
uploadResolve();
await sending;
assert.equal(postCount, 0);
assert.equal(prompt.value, "retain my draft");

const syncUrls = [];
const syncHistory = createMessengerHistoryController({
    requestJson: async (url) => {
        syncUrls.push(url);
        return syncUrls.length === 1 ? {history:[{role:"user",content:"first"}], revision:"r1"}
            : {mode:"append",history:[{role:"assistant",content:"second"}],message_count:2,revision:"r2"};
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{rendered.length=0;}},
    appendMessage:(_role,text)=>rendered.push(text),
});
await syncHistory.load("same");
await syncHistory.load("same");
assert.match(syncUrls[1], /\/sync\?since_revision=r1&message_count=1/);
assert.deepEqual(rendered,["first","second"]);

const pagedUrls = [];
const pagedRows = [];
const pagedButton = { hidden: true, addEventListener(_type, listener) { this.click = listener; } };
const pagedHistory = createMessengerHistoryController({
    loadButton: pagedButton,
    requestJson: async (url) => {
        pagedUrls.push(url);
        if (url.includes("/history?")) return url.includes("before=older-cursor")
            ? {name:"page",history:[{role:"user",content:"older"}],revision:"p1",message_count:61,has_more:false,before:""}
            : {name:"page",history:Array.from({length:60}, (_, i) => ({role:"assistant",content:`new-${i}`})),revision:"p1",message_count:61,has_more:true,before:"older-cursor"};
        throw Object.assign(new Error("legacy path must not be used"), {status:500});
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{pagedRows.length=0;},prependHistory:rows=>pagedRows.unshift(...rows.map(row=>row.text))},
    appendMessage:(_role,text)=>pagedRows.push(text),
});
await pagedHistory.load("page");
assert.match(pagedUrls[0], /\/history\?limit=60$/);
await pagedButton.click();
assert.match(pagedUrls[1], /before=older-cursor/);
assert.equal(pagedRows[0], "older");
assert.equal(pagedRows.length, 61);

const legacyUrls = [];
const legacyRows = [];
const legacyHistory = createMessengerHistoryController({
    requestJson: async (url) => {
        legacyUrls.push(url);
        if (url.includes("/history?")) throw Object.assign(new Error("missing"), {status:404});
        return {history:[{role:"user",content:"legacy"}],revision:"legacy-r",message_count:1};
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{legacyRows.length=0;}},
    appendMessage:(_role,text)=>legacyRows.push(text),
});
await legacyHistory.load("legacy");
assert.match(legacyUrls[0], /\/history\?/);
assert.equal(legacyUrls[1], "/api/sessions/legacy");
assert.deepEqual(legacyRows, ["legacy"]);

const staleUrls = [];
let stalePage = 0;
const staleButton = {hidden:true, addEventListener(_type, listener) { this.click = listener; }};
const staleHistory = createMessengerHistoryController({
    loadButton: staleButton,
    requestJson: async (url) => {
        staleUrls.push(url);
        if (url.includes("before=stale")) throw Object.assign(new Error("stale"), {status:409});
        stalePage += 1;
        return {history:[{role:"assistant",content:`latest-${stalePage}`}],revision:"s",message_count:2,has_more:true,before:"stale"};
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{},prependHistory:()=>{}}, appendMessage:()=>{},
});
await staleHistory.load("stale");
await staleButton.click();
assert.equal(stalePage, 2);
assert.match(staleUrls[2], /\/history\?limit=60$/);

globalThis.window.localStorage = {getItem: (key) => key.endsWith("sessionSync") ? "off" : null};
const oldModeUrls = [];
const oldModeRows = [];
const oldModeButton = {hidden:true, addEventListener(_type, listener) { this.click = listener; }};
const oldMode = createMessengerHistoryController({
    loadButton: oldModeButton,
    requestJson: async (url) => {
        oldModeUrls.push(url);
        return {history:Array.from({length:61}, (_, index) => ({role:"user",content:String(index)})),revision:"old",message_count:61};
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{oldModeRows.length=0;},prependHistory:rows=>oldModeRows.unshift(...rows.map(row=>row.text))},
    appendMessage:(_role,text)=>oldModeRows.push(text),
});
await oldMode.load("old-mode");
assert.equal(oldModeUrls[0], "/api/sessions/old-mode");
assert.equal(oldModeRows.length, 60);
await oldModeButton.click();
assert.equal(oldModeRows.length, 61);

globalThis.window.localStorage = {getItem: () => null};
const toolUrls = [];
const toolRows = [];
let toolCall = 0;
const toolHistory = createMessengerHistoryController({
    requestJson: async (url) => {
        toolUrls.push(url); toolCall += 1;
        if (toolCall === 1) return {history:[],revision:"r1",message_count:0,has_more:false,before:""};
        if (toolCall === 2) return {mode:"append",history:[{role:"tool",content:"private tool"}],revision:"r2",message_count:1};
        return {mode:"append",history:[{role:"assistant",content:"after tool"}],revision:"r3",message_count:2};
    },
    renderer:{conversationVersion:()=>0,resetConversation:()=>{}}, appendMessage:(_role,text)=>toolRows.push(text),
});
await toolHistory.load("tools");
await toolHistory.load("tools");
await toolHistory.load("tools");
assert.match(toolUrls[2], /since_revision=r2&message_count=1/);
assert.deepEqual(toolRows, ["after tool"]);
