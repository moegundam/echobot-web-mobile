import assert from "node:assert/strict";
import { createExpressionDefinitionLoader } from "../echobot/app/web/features/stage/expression-loader.js";

let calls = 0;
let resolveRequest;
const loader = createExpressionDefinitionLoader(() => {
    calls += 1;
    return new Promise(resolve => { resolveRequest = resolve; });
});

const first = loader.load("/expression.json");
const duplicate = loader.load("/expression.json");
await Promise.resolve();
assert.equal(calls, 1, "simultaneous expression events share one fetch");
resolveRequest({ Parameters: [{ Id: "ParamAngleX", Value: 0.4, Blend: "Add" }] });
const [definition, repeated] = await Promise.all([first, duplicate]);
assert.equal(definition, repeated, "all waiters receive the same immutable definition");
assert.deepEqual(definition, {
    parameters: [{ id: "ParamAngleX", value: 0.4, blend: "Add" }],
});

await loader.load("/expression.json");
assert.equal(calls, 1, "completed expression definitions remain cached");

let failures = 0;
const retryLoader = createExpressionDefinitionLoader(async () => {
    failures += 1;
    if (failures === 1) throw new Error("temporary failure");
    return { Parameters: [] };
});
await assert.rejects(retryLoader.load("/retry.json"), /temporary failure/);
await retryLoader.load("/retry.json");
assert.equal(failures, 2, "failed expressions are evicted so a later event can retry");

console.log("live2d expression performance passed");

const { watchStageSize, mouthRms } = await import("../echobot/app/web/features/stage/frame-updates.js");
let onResize;
let frame;
const frames = {
    addEventListener(type, fn) { assert.equal(type, "resize"); onResize = fn; },
    removeEventListener(type, fn) { assert.equal(fn, onResize); onResize = null; },
    requestAnimationFrame(fn) { assert.equal(frame, undefined); frame = fn; return 0; },
    cancelAnimationFrame(id) { assert.equal(id, 0); frame = undefined; },
};
const host = {clientWidth: 300, clientHeight: 500};
const sizes = [];
const dispose = watchStageSize(host, () => sizes.push(host.clientWidth), frames);
for (let i = 1; i <= 100; i++) {
    host.clientWidth = 300 + i;
    onResize();
}
function tick() { const callback = frame; frame = undefined; callback(); }
tick();
onResize();
tick();
assert.deepEqual(sizes, [400]);
onResize();
dispose();
assert.equal(frame, undefined);
assert.equal(onResize, null);

for (let i = 0; i < 180; i++) {
    const samples = Uint8Array.from({length: 1024}, (_, j) => (i * j + 128) & 255);
    const old = Math.sqrt(samples.reduce((sum, n) => sum + ((n - 128) / 128) ** 2, 0) / samples.length);
    assert.equal(mouthRms(samples), old);
}
