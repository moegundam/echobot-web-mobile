const ENGINE_SCRIPTS = [
    "/web/assets/vendor/pixi.min.js",
    "/web/assets/vendor/live2dcubismcore.min.js",
    "/web/assets/vendor/cubism4.min.js",
];

let enginePromise = null;

export function hasLive2DEngine(target = window) {
    return Boolean(target?.PIXI?.Application && target.PIXI?.live2d?.Live2DModel);
}

export async function ensureLive2DEngine({ documentRef = document, target = window } = {}) {
    if (hasLive2DEngine(target)) return target.PIXI;
    if (!enginePromise) {
        enginePromise = loadEngine(documentRef, target).catch((error) => {
            enginePromise = null;
            throw error;
        });
    }
    await enginePromise;
    if (hasLive2DEngine(target)) return target.PIXI;
    enginePromise = null;
    return await ensureLive2DEngine({ documentRef, target });
}

async function loadEngine(documentRef, target) {
    for (const src of ENGINE_SCRIPTS) {
        if (!hasScript(documentRef, src)) await loadScript(documentRef, src);
    }
    if (!hasLive2DEngine(target)) throw new Error("Live2D engine did not initialize");
    return target.PIXI;
}

function hasScript(documentRef, src) {
    return Boolean(documentRef.querySelector?.(`script[data-live2d-engine-src="${src}"]`));
}

function loadScript(documentRef, src) {
    return new Promise((resolve, reject) => {
        const script = documentRef.createElement("script");
        script.src = src;
        script.async = false;
        script.dataset.live2dEngineSrc = src;
        script.onload = resolve;
        script.onerror = () => { script.remove?.(); reject(new Error(`Unable to load Live2D engine: ${src}`)); };
        (documentRef.head || documentRef.body).appendChild(script);
    });
}
