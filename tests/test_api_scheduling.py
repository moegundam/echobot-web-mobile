from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_test_context,
    write_test_cron_jobs,
    write_test_heartbeat_file,
)


class SchedulingApiTests(unittest.TestCase):
    def test_cron_endpoints_return_status_and_job_list(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_cron_jobs(workspace)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
            )

            with TestClient(app) as client:
                status = client.get("/api/cron/status")
                jobs = client.get("/api/cron/jobs?include_disabled=true")

            self.assertEqual(200, status.status_code)
            self.assertTrue(status.json()["enabled"])
            self.assertEqual(2, status.json()["jobs"])
            self.assertTrue(status.json()["next_run_at"])

            self.assertEqual(200, jobs.status_code)
            payload = jobs.json()
            self.assertEqual(2, len(payload["jobs"]))
            jobs_by_id = {
                item["id"]: item
                for item in payload["jobs"]
            }
            self.assertEqual("Morning summary", jobs_by_id["job_enabled"]["name"])
            self.assertEqual("every 3600s", jobs_by_id["job_enabled"]["schedule"])
            self.assertEqual("agent", jobs_by_id["job_enabled"]["payload_kind"])
            self.assertTrue(jobs_by_id["job_enabled"]["enabled"])
            self.assertEqual("Disabled reminder", jobs_by_id["job_disabled"]["name"])
            self.assertEqual("error", jobs_by_id["job_disabled"]["last_status"])
            self.assertEqual("network timeout", jobs_by_id["job_disabled"]["last_error"])

    def test_cron_delete_endpoint_removes_job_and_returns_not_found_afterwards(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_cron_jobs(workspace)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
            )

            with TestClient(app) as client:
                deleted = client.delete("/api/cron/jobs/job_enabled")
                jobs = client.get("/api/cron/jobs?include_disabled=true")
                missing = client.delete("/api/cron/jobs/job_enabled")

            self.assertEqual(200, deleted.status_code)
            self.assertEqual(
                {
                    "deleted": True,
                    "job_id": "job_enabled",
                },
                deleted.json(),
            )

            self.assertEqual(200, jobs.status_code)
            payload = jobs.json()
            self.assertEqual(1, len(payload["jobs"]))
            self.assertEqual("job_disabled", payload["jobs"][0]["id"])

            saved = json.loads(
                (workspace / ".echobot" / "cron" / "jobs.json").read_text(encoding="utf-8"),
            )
            self.assertEqual(1, len(saved["jobs"]))
            self.assertEqual("job_disabled", saved["jobs"][0]["id"])

            self.assertEqual(404, missing.status_code)
            self.assertEqual("Cron job not found: job_enabled", missing.json()["detail"])

    def test_heartbeat_endpoint_returns_content_and_allows_updates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            write_test_heartbeat_file(
                workspace,
                "# HEARTBEAT.md\n\n- [ ] Check inbox\n",
            )
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
            )

            updated_content = "# HEARTBEAT.md\n\n- [ ] Review roadmap\n"

            with TestClient(app) as client:
                heartbeat = client.get("/api/heartbeat")
                saved = client.put(
                    "/api/heartbeat",
                    json={"content": updated_content},
                )

            self.assertEqual(200, heartbeat.status_code)
            self.assertTrue(heartbeat.json()["enabled"])
            self.assertEqual(60, heartbeat.json()["interval_seconds"])
            self.assertEqual("HEARTBEAT.md", heartbeat.json()["file_path"])
            self.assertEqual("# HEARTBEAT.md\n\n- [ ] Check inbox\n", heartbeat.json()["content"])
            self.assertTrue(heartbeat.json()["has_meaningful_content"])

            self.assertEqual(200, saved.status_code)
            self.assertEqual(updated_content, saved.json()["content"])
            self.assertTrue(saved.json()["has_meaningful_content"])
            self.assertEqual(
                updated_content,
                (workspace / ".echobot" / "HEARTBEAT.md").read_text(encoding="utf-8"),
            )
