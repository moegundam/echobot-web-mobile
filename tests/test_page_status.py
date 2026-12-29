from pathlib import Path
import subprocess


def test_page_status_safe_text_and_retranslation():
    subprocess.run(["node", "--input-type=module", "-e", """
        import assert from "node:assert/strict";
        import { createPageStatus } from "./echobot/app/web/modules/page-status.js";
        const output = {};
        const state = { statusKey: "loaded", statusParams: { count: 2 } };
        let language = "zh";
        const t = (key, params) => language + key + params.count;
        const status = createPageStatus({ state, output, t, restoreKey: true });
        status.refreshStatus();
        assert.equal(output.textContent, "zhloaded2");
        status.setRawStatus("<raw>");
        assert.equal(output.textContent, "<raw>");
        language = "en";
        status.setRawStatus("");
        assert.equal(output.textContent, "enloaded2");
        status.setStatusKey("loading", { count: 3 });
        assert.equal(output.textContent, "enloading3");
        const replace = createPageStatus({ state, output, t });
        replace.setRawStatus("");
        assert.equal(output.textContent, "");
        assert.equal(state.statusKey, "");
        assert.equal(output.innerHTML, undefined);
    """], cwd=Path(__file__).resolve().parents[1], check=True)
