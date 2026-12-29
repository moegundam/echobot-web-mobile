import { resolveShellSessionName } from "../shell-session-links.js";

export function initModelMonitor({ request, t }) {
    const el = id => document.getElementById(id);
    const panel = el("model-monitor");
    const session = el("budget-session");
    const calculate = el("budget-calculate");
    const refresh = el("metrics-refresh");
    let metrics;
    let metricsFailed = false;
    let budgetRequest;
    let estimate;
    let sequence = 0;
    let invalid = false;

    const n = v => Number.isFinite(v) ? v.toLocaleString(undefined, { maximumFractionDigits: 2 }) : "—";

    function renderBudget() {
        const output = el("budget-result");
        output.textContent = invalid ? t("meter.invalid") : "";
        delete output.dataset.state;
        if (estimate) {
            const over = estimate.excess > 0;
            output.dataset.state = over ? "excess" : "ok";
            const summary = t("meter.used", {
                history: n(estimate.history), summary: n(estimate.compressed_summary),
                prompt: n(estimate.character_prompt), memory: n(estimate.memory),
            });
            const balance = t(over ? "meter.excess" : "meter.left", {
                n: n(over ? estimate.excess : estimate.available),
            });
            output.textContent = summary + "\n" + balance;
        }
    }

    function render() {
        renderBudget();
        renderMetrics();
    }

    function renderMetrics() {
        const body = el("metrics-body");
        body.replaceChildren();
        const summary = el("metrics-summary");
        summary.setAttribute("aria-busy", String(refresh.disabled));
        summary.textContent = refresh.disabled ? t("admin.loading")
            : metricsFailed ? t("meter.unavailable") : !metrics ? t("admin.unknown") : [
            t("meter.queue", metrics.queue),
            t("meter.summary", {
                n: metrics.request_total, errors: metrics.error_rate == null ? "—" : n(metrics.error_rate * 100) + "%",
                canceled: metrics.canceled_total, rejected: metrics.rejected_total, fallback: metrics.fallback_total,
            }),
        ].join("\n");
        if (!metrics) return;
        const rows = [
            ["meter.wait", "wait_ms", "wait_samples"],
            ["meter.ttft", "ttft_ms", "ttft_samples"],
            ["meter.latency", "latency_ms", "latency_samples"],
            ["meter.rate", "output_tokens_per_second", "output_rate_samples"],
        ];
        for (const [name, key, count] of rows) {
            const row = body.insertRow();
            const label = document.createElement("th");
            label.scope = "row";
            label.textContent = t(name);
            row.append(label);
            for (const field of [count, key + "_p50", key + "_p95"]) {
                row.insertCell().textContent = n(metrics[field]);
            }
        }
    }

    async function update() {
        if (refresh.disabled) return;
        refresh.disabled = true;
        metricsFailed = false;
        renderMetrics();
        try {
            metrics = await request("/api/admin/local-models/metrics", { cache: "no-store" });
        } catch {
            metricsFailed = true;
            metrics = null;
        } finally {
            refresh.disabled = false;
            renderMetrics();
        }
    }

    refresh.addEventListener("click", update);
    panel.addEventListener("toggle", () => {
        if (!panel.open) return;
        if (!session.value) session.value = resolveShellSessionName();
        void update();
    });
    const form = el("budget-form");
    form.addEventListener("input", () => {
        sequence++;
        budgetRequest?.abort();
        invalid = false;
        estimate = null;
        calculate.disabled = false;
        renderBudget();
    });
    form.addEventListener("submit", async event => {
        event.preventDefault();
        budgetRequest?.abort();
        budgetRequest = new AbortController();
        const token = ++sequence;
        const query = new URLSearchParams(new FormData(form));
        calculate.disabled = true;
        try {
            const result = await request("/api/admin/context-budget?" + query, { cache: "no-store", signal: budgetRequest.signal });
            if (token !== sequence) return;
            invalid = false;
            estimate = result;
        } catch {
            if (token !== sequence) return;
            invalid = true;
            estimate = null;
        } finally {
            if (token === sequence) {
                calculate.disabled = false;
                renderBudget();
            }
        }
    });
    return { render };
}
