import assert from "node:assert/strict";
import { createMouthParameterWriter } from "../echobot/app/web/features/stage/live2d.js";

const calls = [];
const coreModel = {
    setParameterValueById(parameterId, value) {
        calls.push([parameterId, value]);
    },
};

const configuredIds = ["MouthA", "MouthB"];
const writer = createMouthParameterWriter({
    coreModel,
    lipSyncParameterIds: configuredIds,
    mouthFormParameterId: "MouthForm",
});

// The audio frame loop must keep every parameter update while avoiding
// per-frame configuration work. Mutating the source config must not change an
// already loaded model's target parameters.
configuredIds.push("UnexpectedAfterLoad");
for (let frame = 0; frame < 180; frame += 1) {
    writer.write(frame / 180);
}

assert.equal(calls.length, 180 * 3);
assert.deepEqual(calls.slice(0, 3), [
    ["MouthA", 0],
    ["MouthB", 0],
    ["MouthForm", 0],
]);
assert.equal(calls.some(([id]) => id === "UnexpectedAfterLoad"), false);
assert.deepEqual(calls.slice(-3), [
    ["MouthA", 179 / 180],
    ["MouthB", 179 / 180],
    ["MouthForm", 0],
]);

const fallbackCalls = [];
createMouthParameterWriter({
    coreModel: { setParameterValueById: (...args) => fallbackCalls.push(args) },
    lipSyncParameterIds: [],
}).write(0.5);
assert.deepEqual(fallbackCalls, [
    ["ParamMouthOpenY", 0.5],
    ["PARAM_MOUTH_OPEN_Y", 0.5],
    ["MouthOpenY", 0.5],
]);

console.log("live performance parameter writer passed");
