"""Operator workflows using synthetic, isolated user data."""
from pathlib import Path
import subprocess

from fastapi.testclient import TestClient
from test_session_efficiency import make_app

from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER


def test_dashboard_permissions_and_projection(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_HEADER_ENABLED", "true")
    monkeypatch.setenv("ECHOBOT_TRUSTED_USER_REQUIRED", "true")
    monkeypatch.setenv("ECHOBOT_ADMIN_ALLOWLIST", "alpha@example.test")
    alpha = {DEFAULT_TRUSTED_USER_HEADER: "alpha@example.test"}
    beta = {DEFAULT_TRUSTED_USER_HEADER: "beta@example.test"}
    with TestClient(make_app(tmp_path)) as client:
        url = "/api/admin/overview"
        assert client.get(url, headers=beta).status_code == 403
        assert client.get(url).status_code in (401, 403)
        client.post("/api/sessions", headers=alpha, json={"name": "demo"})
        client.post("/api/sessions", headers=beta, json={"name": "only-beta"})
        response = client.get(url, headers=alpha)
        assert response.status_code == 200
        data = response.json()
        assert "demo" in {row["name"] for row in data["recent"]}
        assert not any(key in response.text for key in (
            "only-beta", "prompt", "api_key", "base_url", "history", "arguments",
        ))
        assert "pending_memory" in data and "pending_tools" in data
        assert "no-store" in response.headers["cache-control"]


def test_management_client():
    subprocess.run(["node", "tests/management_upgrade.mjs"],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=15)


def test_dashboard_does_not_expire_or_reconcile_approvals(tmp_path):
    import asyncio
    import sqlite3
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from echobot.app.services.admin_overview import _tool_count
    from echobot.tools.approvals import ApprovalRequestStore
    from test_tool_policy import _context

    path = tmp_path / "isolated.sqlite3"
    now = datetime.now(UTC)
    approvals = ApprovalRequestStore(path, ttl_seconds=1, now_factory=lambda: now)
    runtime = SimpleNamespace(context=SimpleNamespace(owner_user_id="one", approval_store=approvals))
    assert asyncio.run(_tool_count(runtime)) == 0 and not path.exists()
    for user_id in ("one", "two"):
        asyncio.run(approvals.create(
            context=_context(user_id=user_id), tool_call_id="call-" + user_id,
            tool_name="record", arguments_sha256="a" * 64,
        ))
    assert asyncio.run(_tool_count(runtime)) == 1
    now += timedelta(seconds=2)
    assert asyncio.run(_tool_count(runtime)) == 0
    db = sqlite3.connect(path)
    try:
        assert db.execute("SELECT status FROM approval_requests").fetchall() == [("pending",)] * 2
    finally:
        db.close()
