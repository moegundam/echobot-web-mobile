import assert from "node:assert/strict";
import { ensureLive2DEngine, hasLive2DEngine } from "../echobot/app/web/modules/live2d-engine.js";

const requested = [];
const target = {};
const documentRef = {
    head: { appendChild(script) {
        requested.push(script.src);
        if (script.src.endsWith("cubism4.min.js")) target.PIXI = {Application: class {}, live2d: {Live2DModel: class {}}};
        script.onload();
    }},
    createElement: () => ({dataset:{}, remove() {}}),
    querySelector: () => null,
};
assert.equal(hasLive2DEngine(target), false);
const add = documentRef.head.appendChild;
let removed = false;
documentRef.head.appendChild = script => {
    script.remove = () => { removed = true; };
    script.onerror();
};
await assert.rejects(ensureLive2DEngine({documentRef, target}), /Unable to load/);
assert.equal(removed, true);
documentRef.head.appendChild = add;
await Promise.all([
    ensureLive2DEngine({documentRef, target}),
    ensureLive2DEngine({documentRef, target}),
]);
assert.deepEqual(requested, [
    "/web/assets/vendor/pixi.min.js",
    "/web/assets/vendor/live2dcubismcore.min.js",
    "/web/assets/vendor/cubism4.min.js",
]);
assert.equal(hasLive2DEngine(target), true);
console.log("lazy live2d passed");
