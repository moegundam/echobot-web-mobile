import { optimizationEnabled } from "../../modules/optimizations.js";

// One in-flight post and one coalesced subtitle per turn. The final event
// always carries the complete reply, even if a slow stage missed a preview.
export function stageDelivery({ start, delta, final, signal, current }) {
    const batch = optimizationEnabled("stageBatch");
    const controller = new AbortController();
    let pending = "";
    let timer = null;
    let active = null;
    let finished = false;

    function cancel() {
        clearTimeout(timer);
        timer = null;
        pending = "";
        controller.abort();
        signal.removeEventListener("abort", cancel);
    }

    function valid() {
        return !signal.aborted && !controller.signal.aborted && current();
    }

    async function send(post, value) {
        if (!valid()) return;
        const request = new AbortController();
        const abort = () => request.abort();
        controller.signal.addEventListener("abort", abort, { once: true });
        const timeout = setTimeout(abort, 1500);
        try {
            await post(value, request.signal);
        } catch {
            // Stage is best effort. A failed preview must never break chat.
        } finally {
            clearTimeout(timeout);
            controller.signal.removeEventListener("abort", abort);
        }
    }

    function schedule() {
        if (timer || finished || !valid() || !pending) return;
        timer = setTimeout(async () => {
            timer = null;
            if (active) return;
            active = flush();
            await active;
            active = null;
            schedule();
        }, 60);
    }

    async function flush() {
        const text = pending;
        pending = "";
        if (text) await send(delta, text);
    }

    signal.addEventListener("abort", cancel, { once: true });
    return {
        async begin() {
            active = send(start);
            if (!batch) await active;
            active.finally(() => {
                active = null;
                schedule();
            });
        },
        write(text) {
            if (!valid() || finished) return;
            if (!batch) return send(delta, text);
            // Drop further previews on overflow, never reorder or skip a middle chunk.
            if (pending.length + text.length <= 16384) pending += text;
            else finished = true;
            schedule();
        },
        async finish(message) {
            finished = true;
            clearTimeout(timer);
            await active;
            if (!valid()) return;
            await flush();
            if (!valid()) return;
            await send(final, message);
        },
        cancel,
    };
}
