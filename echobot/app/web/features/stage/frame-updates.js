// Keep the original 1024 samples. Scale once after accumulating integer squares.
export function mouthRms(samples) {
    let total = 0;
    for (let i = 0; i < samples.length; i++) {
        const offset = samples[i] - 128;
        total += offset * offset;
    }
    return Math.sqrt(total / samples.length) / 128;
}

// The model is fitted once before the observer starts. Both the canvas and the
// model must use the latest host dimensions, including non-window layout changes.
export function watchStageSize(host, fit, view = window) {
    let width = host.clientWidth;
    let height = host.clientHeight;
    let pending = null;
    function schedule() {
        if (pending !== null) return;
        pending = view.requestAnimationFrame(() => {
            pending = null;
            if (width === host.clientWidth && height === host.clientHeight) return;
            width = host.clientWidth;
            height = host.clientHeight;
            fit();
        });
    }
    const observer = view.ResizeObserver ? new view.ResizeObserver(schedule) : null;
    if (observer) observer.observe(host);
    else view.addEventListener("resize", schedule);
    return () => {
        if (observer) observer.disconnect();
        else view.removeEventListener("resize", schedule);
        if (pending !== null) view.cancelAnimationFrame(pending);
    };
}
