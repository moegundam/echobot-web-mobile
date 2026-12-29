from pathlib import Path

from fastapi.testclient import TestClient
from test_session_efficiency import make_app


def test_installable_manifest_and_scoped_worker_do_not_cache_private_data(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        manifest = client.get("/web/assets/echobot.webmanifest")
        assert manifest.status_code == 200
        data = manifest.json()
        assert data["start_url"] == "/messenger"
        assert data["display"] == "standalone"
        assert all(client.get(icon["src"]).status_code == 200 for icon in data["icons"])
        worker = client.get("/echobot-sw.js")
        assert worker.status_code == 200
        assert "javascript" in worker.headers["content-type"]
        assert "no-cache" in worker.headers["cache-control"]
        assert "caches." not in worker.text
        assert "localStorage" not in worker.text
        assert "text/html" in worker.text
        assert "echobot.webmanifest" in client.get("/messenger").text


def test_success_without_stream_body_never_replays_a_post():
    import subprocess
    subprocess.run(["node", "--input-type=module", "-e", """
        import { requestChatStream } from "./echobot/app/web/modules/api.js";
        import assert from "node:assert/strict";
        const sent = [];
        globalThis.fetch = async (url) => {
            sent.push(url);
            return { ok: true, body: null, json: async () => ({}) };
        };
        await assert.rejects(requestChatStream({prompt: "fixture"}, {}));
        assert.deepEqual(sent, ["/api/chat/stream"]);
    """], cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
