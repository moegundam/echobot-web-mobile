from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.app.auth import DEFAULT_TRUSTED_USER_HEADER
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_approval_test_context,
    build_test_asr_service,
    build_test_tts_service,
)


class ApprovalApiTests(unittest.TestCase):
    def test_tool_approval_api_resumes_exact_call_once_and_is_user_scoped(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": (
                        "admin-a@example.test,admin-b@example.test"
                    ),
                    "ECHOBOT_OPERATOR_ALLOWLIST": "",
                },
                clear=False,
            ):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_approval_test_context,
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            admin_a = {DEFAULT_TRUSTED_USER_HEADER: "admin-a@example.test"}
            admin_b = {DEFAULT_TRUSTED_USER_HEADER: "admin-b@example.test"}
            ordinary_user = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            admin_a_json = {**admin_a, "content-type": "application/json"}
            admin_b_json = {**admin_b, "content-type": "application/json"}
            with TestClient(app) as client:
                openapi = client.get("/openapi.json", headers=admin_a).json()
                for action in ("approve", "reject", "resume"):
                    operation = openapi["paths"][
                        f"/api/tool-approvals/{{approval_id}}/{action}"
                    ]["post"]
                    self.assertIn("requestBody", operation)
                chat_request_properties = openapi["components"]["schemas"][
                    "ChatRequest"
                ]["properties"]
                self.assertNotIn("actor_user_id", chat_request_properties)
                self.assertNotIn("actor_role", chat_request_properties)

                started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-api",
                        "prompt": "perform the write",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, started.status_code)
                job_id = started.json()["job_id"]

                job = client.get(f"/api/chat/jobs/{job_id}", headers=admin_a)
                for _ in range(100):
                    if job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                    job = client.get(
                        f"/api/chat/jobs/{job_id}",
                        headers=admin_a,
                    )
                self.assertEqual("waiting_for_approval", job.json()["status"])

                blocked_turn = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-api",
                        "prompt": "overtake the pending tool",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(409, blocked_turn.status_code)
                self.assertIn(
                    "pending tool approval",
                    blocked_turn.json()["detail"],
                )

                approvals = client.get("/api/tool-approvals", headers=admin_a)
                self.assertEqual(200, approvals.status_code)
                self.assertEqual(1, len(approvals.json()["approvals"]))
                approval_id = approvals.json()["approvals"][0]["approval_id"]

                self.assertEqual(
                    403,
                    client.get(
                        "/api/tool-approvals",
                        headers=ordinary_user,
                    ).status_code,
                )
                self.assertEqual(
                    404,
                    client.post(
                        f"/api/tool-approvals/{approval_id}/approve",
                        headers=admin_b_json,
                    ).status_code,
                )

                cross_site_form = client.post(
                    f"/api/tool-approvals/{approval_id}/approve",
                    headers=admin_a,
                )
                self.assertEqual(415, cross_site_form.status_code)
                rejected_extra_body = client.post(
                    f"/api/tool-approvals/{approval_id}/approve",
                    headers=admin_a_json,
                    json={"actor_role": "admin"},
                )
                self.assertEqual(422, rejected_extra_body.status_code)

                approved = client.post(
                    f"/api/tool-approvals/{approval_id}/approve",
                    headers=admin_a_json,
                )
                self.assertEqual(200, approved.status_code)
                self.assertEqual("approved", approved.json()["status"])

                user_runtime = asyncio.run(
                    app.state.runtime.for_user("admin-a@example.test")
                )
                job_store = user_runtime.context.coordinator._jobs
                with patch.object(
                    job_store,
                    "set_completed",
                    side_effect=RuntimeError(
                        "simulated crash after visible session save"
                    ),
                ):
                    interrupted_resume = client.post(
                        f"/api/tool-approvals/{approval_id}/resume",
                        headers=admin_a_json,
                    )
                self.assertEqual(409, interrupted_resume.status_code)
                visible_after_interruption = user_runtime.context.session_store.load_session(
                    "approval-api"
                )
                visible_history_after_interruption = [
                    message.to_dict()
                    for message in visible_after_interruption.history
                ]

                resumed = client.post(
                    f"/api/tool-approvals/{approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, resumed.status_code)
                self.assertEqual("completed", resumed.json()["status"])
                visible_after_recovery = user_runtime.context.session_store.load_session(
                    "approval-api"
                )
                self.assertEqual(
                    visible_history_after_interruption,
                    [
                        message.to_dict()
                        for message in visible_after_recovery.history
                    ],
                )

                write_tool = user_runtime.context.tool_registry_factory(
                    "approval-api",
                    False,
                ).get("approval_api_write")
                provider = user_runtime.context.agent.provider
                self.assertEqual(
                    [{"value": "exact-original"}],
                    write_tool.invocations,
                )
                self.assertEqual(2, provider.calls)

                repeated = client.post(
                    f"/api/tool-approvals/{approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, repeated.status_code)
                self.assertEqual("completed", repeated.json()["status"])
                repeated_approve = client.post(
                    f"/api/tool-approvals/{approval_id}/approve",
                    headers=admin_a_json,
                )
                self.assertEqual(200, repeated_approve.status_code)
                self.assertEqual("consumed", repeated_approve.json()["status"])
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)

                persisted_visible = user_runtime.context.session_store.load_session(
                    "approval-api"
                )
                visible_receipts = persisted_visible.metadata["visible_finalizations"]
                visible_key = (
                    f"approval:{approval_id}:visible:completed"
                )
                original_visible_receipt = json.loads(
                    json.dumps(visible_receipts[visible_key])
                )
                visible_receipts[visible_key]["message_index"] = 0
                user_runtime.context.session_store.save_session(persisted_visible)
                tampered_retry = client.post(
                    f"/api/tool-approvals/{approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(409, tampered_retry.status_code)
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)
                persisted_visible = user_runtime.context.session_store.load_session(
                    "approval-api"
                )
                persisted_visible.metadata["visible_finalizations"][visible_key] = (
                    original_visible_receipt
                )
                user_runtime.context.session_store.save_session(persisted_visible)

                reject_started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-reject",
                        "prompt": "perform another write",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, reject_started.status_code)
                reject_job_id = reject_started.json()["job_id"]
                reject_job = client.get(
                    f"/api/chat/jobs/{reject_job_id}",
                    headers=admin_a,
                )
                for _ in range(100):
                    if reject_job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                    reject_job = client.get(
                        f"/api/chat/jobs/{reject_job_id}",
                        headers=admin_a,
                    )
                self.assertEqual(
                    "waiting_for_approval",
                    reject_job.json()["status"],
                )
                reject_approvals = client.get(
                    "/api/tool-approvals",
                    headers=admin_a,
                    params={"session_name": "approval-reject"},
                )
                self.assertEqual(200, reject_approvals.status_code)
                reject_approval_id = reject_approvals.json()["approvals"][0][
                    "approval_id"
                ]

                with patch.object(
                    job_store,
                    "set_cancelled",
                    side_effect=RuntimeError(
                        "simulated crash after rejection message save"
                    ),
                ):
                    interrupted_reject = client.post(
                        f"/api/tool-approvals/{reject_approval_id}/reject",
                        headers=admin_a_json,
                    )
                self.assertEqual(409, interrupted_reject.status_code)
                reject_visible_after_interruption = (
                    user_runtime.context.session_store.load_session(
                        "approval-reject"
                    )
                )
                reject_history_after_interruption = [
                    message.to_dict()
                    for message in reject_visible_after_interruption.history
                ]

                rejected = client.post(
                    f"/api/tool-approvals/{reject_approval_id}/reject",
                    headers=admin_a_json,
                )
                self.assertEqual(200, rejected.status_code)
                self.assertEqual("cancelled", rejected.json()["status"])
                reject_visible_after_recovery = (
                    user_runtime.context.session_store.load_session(
                        "approval-reject"
                    )
                )
                self.assertEqual(
                    reject_history_after_interruption,
                    [
                        message.to_dict()
                        for message in reject_visible_after_recovery.history
                    ],
                )
                self.assertEqual(1, len(write_tool.invocations))
                repeated_reject = client.post(
                    f"/api/tool-approvals/{reject_approval_id}/reject",
                    headers=admin_a_json,
                )
                self.assertEqual(200, repeated_reject.status_code)
                self.assertEqual("cancelled", repeated_reject.json()["status"])
                self.assertEqual(
                    reject_history_after_interruption,
                    [
                        message.to_dict()
                        for message in user_runtime.context.session_store.load_session(
                            "approval-reject"
                        ).history
                    ],
                )
                rejected_resume = client.post(
                    f"/api/tool-approvals/{reject_approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(409, rejected_resume.status_code)
                self.assertEqual(1, len(write_tool.invocations))

                waiting_calls_before = provider.calls
                waiting_writes_before = len(write_tool.invocations)
                waiting_started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-wait-input",
                        "prompt": "perform the write then ask follow-up",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, waiting_started.status_code)
                waiting_job_id = waiting_started.json()["job_id"]
                waiting_job = None
                for _ in range(100):
                    waiting_job = client.get(
                        f"/api/chat/jobs/{waiting_job_id}",
                        headers=admin_a,
                    )
                    if waiting_job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                assert waiting_job is not None
                self.assertEqual("waiting_for_approval", waiting_job.json()["status"])
                waiting_approvals = client.get(
                    "/api/tool-approvals",
                    headers=admin_a,
                    params={"session_name": "approval-wait-input"},
                ).json()["approvals"]
                waiting_approval_id = next(
                    item["approval_id"]
                    for item in waiting_approvals
                    if item["status"] == "pending"
                )
                self.assertEqual(
                    200,
                    client.post(
                        f"/api/tool-approvals/{waiting_approval_id}/approve",
                        headers=admin_a_json,
                    ).status_code,
                )
                waiting_resumed = client.post(
                    f"/api/tool-approvals/{waiting_approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, waiting_resumed.status_code)
                self.assertEqual("waiting_for_input", waiting_resumed.json()["status"])
                waiting_repeated = client.post(
                    f"/api/tool-approvals/{waiting_approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, waiting_repeated.status_code)
                self.assertEqual("waiting_for_input", waiting_repeated.json()["status"])
                waiting_repeated_approve = client.post(
                    f"/api/tool-approvals/{waiting_approval_id}/approve",
                    headers=admin_a_json,
                )
                self.assertEqual(200, waiting_repeated_approve.status_code)
                self.assertEqual(
                    "consumed",
                    waiting_repeated_approve.json()["status"],
                )
                self.assertEqual(waiting_calls_before + 2, provider.calls)
                self.assertEqual(
                    waiting_writes_before + 1,
                    len(write_tool.invocations),
                )

                chained_calls_before = provider.calls
                chained_writes_before = len(write_tool.invocations)
                chained_started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-chain",
                        "prompt": "perform the write then request second approval",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, chained_started.status_code)
                chained_job_id = chained_started.json()["job_id"]
                chained_job = None
                for _ in range(100):
                    chained_job = client.get(
                        f"/api/chat/jobs/{chained_job_id}",
                        headers=admin_a,
                    )
                    if chained_job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                assert chained_job is not None
                chained_approvals = client.get(
                    "/api/tool-approvals",
                    headers=admin_a,
                    params={"session_name": "approval-chain"},
                ).json()["approvals"]
                first_chained_approval_id = next(
                    item["approval_id"]
                    for item in chained_approvals
                    if item["status"] == "pending"
                )
                self.assertEqual(
                    200,
                    client.post(
                        f"/api/tool-approvals/{first_chained_approval_id}/approve",
                        headers=admin_a_json,
                    ).status_code,
                )
                chained_resumed = client.post(
                    f"/api/tool-approvals/{first_chained_approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, chained_resumed.status_code)
                self.assertEqual(
                    "waiting_for_approval",
                    chained_resumed.json()["status"],
                )
                next_approval_id = chained_resumed.json()["pending_approval"][
                    "approval_id"
                ]
                self.assertNotEqual(first_chained_approval_id, next_approval_id)
                chained_repeated = client.post(
                    f"/api/tool-approvals/{first_chained_approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, chained_repeated.status_code)
                self.assertEqual(
                    next_approval_id,
                    chained_repeated.json()["pending_approval"]["approval_id"],
                )
                chained_repeated_approve = client.post(
                    f"/api/tool-approvals/{first_chained_approval_id}/approve",
                    headers=admin_a_json,
                )
                self.assertEqual(200, chained_repeated_approve.status_code)
                self.assertEqual(
                    "consumed",
                    chained_repeated_approve.json()["status"],
                )
                self.assertEqual(chained_calls_before + 2, provider.calls)
                self.assertEqual(
                    chained_writes_before + 1,
                    len(write_tool.invocations),
                )

    def test_unreceipted_continuation_retry_requires_explicit_operator_action(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": (
                        "admin-a@example.test,admin-b@example.test"
                    ),
                    "ECHOBOT_OPERATOR_ALLOWLIST": "",
                },
                clear=False,
            ):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_approval_test_context,
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            admin_a = {DEFAULT_TRUSTED_USER_HEADER: "admin-a@example.test"}
            admin_b = {DEFAULT_TRUSTED_USER_HEADER: "admin-b@example.test"}
            ordinary_user = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            admin_a_json = {**admin_a, "content-type": "application/json"}
            endpoint_template = (
                "/api/tool-approvals/{approval_id}/continuation/reconcile-retry"
            )
            with TestClient(app) as client:
                openapi = client.get("/openapi.json", headers=admin_a).json()
                operation = openapi["paths"][
                    "/api/tool-approvals/{approval_id}/continuation/reconcile-retry"
                ]["post"]
                self.assertIn("requestBody", operation)

                started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "approval-reconcile",
                        "prompt": "perform the write",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, started.status_code)
                job_id = started.json()["job_id"]
                job = client.get(f"/api/chat/jobs/{job_id}", headers=admin_a)
                for _ in range(100):
                    if job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                    job = client.get(f"/api/chat/jobs/{job_id}", headers=admin_a)
                self.assertEqual("waiting_for_approval", job.json()["status"])
                approvals = client.get(
                    "/api/tool-approvals",
                    headers=admin_a,
                    params={"session_name": "approval-reconcile"},
                ).json()["approvals"]
                approval_id = approvals[0]["approval_id"]
                endpoint = endpoint_template.format(approval_id=approval_id)

                self.assertEqual(
                    403,
                    client.post(
                        endpoint,
                        headers=ordinary_user,
                        json={"acknowledge_unreceipted_continuation": True},
                    ).status_code,
                )
                self.assertEqual(
                    404,
                    client.post(
                        endpoint,
                        headers={**admin_b, "content-type": "application/json"},
                        json={"acknowledge_unreceipted_continuation": True},
                    ).status_code,
                )
                self.assertEqual(
                    415,
                    client.post(endpoint, headers=admin_a, content="{}").status_code,
                )
                self.assertEqual(
                    422,
                    client.post(
                        endpoint,
                        headers=admin_a_json,
                        json={"acknowledge_unreceipted_continuation": False},
                    ).status_code,
                )
                self.assertEqual(
                    409,
                    client.post(
                        endpoint,
                        headers=admin_a_json,
                        json={"acknowledge_unreceipted_continuation": True},
                    ).status_code,
                )
                self.assertEqual(
                    200,
                    client.post(
                        f"/api/tool-approvals/{approval_id}/approve",
                        headers=admin_a_json,
                    ).status_code,
                )

                user_runtime = asyncio.run(
                    app.state.runtime.for_user("admin-a@example.test")
                )
                agent_session_store = user_runtime.context.agent_session_store
                original_save_session = agent_session_store.save_session

                def fail_continuation_receipt(session):
                    markers = session.metadata.get("approval_continuations")
                    if isinstance(markers, dict) and approval_id in markers:
                        raise OSError("simulated unreceipted continuation")
                    return original_save_session(session)

                with patch.object(
                    agent_session_store,
                    "save_session",
                    side_effect=fail_continuation_receipt,
                ):
                    failed_resume = client.post(
                        f"/api/tool-approvals/{approval_id}/resume",
                        headers=admin_a_json,
                    )
                self.assertEqual(409, failed_resume.status_code)
                write_tool = user_runtime.context.tool_registry_factory(
                    "approval-reconcile",
                    False,
                ).get("approval_api_write")
                provider = user_runtime.context.agent.provider
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)

                reconciled = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={"acknowledge_unreceipted_continuation": True},
                )
                self.assertEqual(200, reconciled.status_code)
                self.assertEqual("retry_authorized", reconciled.json()["resolution"])
                self.assertTrue(reconciled.json()["resume_required"])
                self.assertEqual(
                    "waiting_for_approval",
                    reconciled.json()["job"]["status"],
                )
                warning = reconciled.json()["warning"]["message"]
                self.assertIn("does not re-run the approved tool", warning)
                self.assertNotIn("perform the write", warning)
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)

                repeated = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={"acknowledge_unreceipted_continuation": True},
                )
                self.assertEqual(200, repeated.status_code)
                self.assertEqual(
                    reconciled.json()["continuation_run_id"],
                    repeated.json()["continuation_run_id"],
                )
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)

                resumed = client.post(
                    f"/api/tool-approvals/{approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, resumed.status_code)
                self.assertEqual("completed", resumed.json()["status"])
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(3, provider.calls)

                no_longer_unconfirmed = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={"acknowledge_unreceipted_continuation": True},
                )
                self.assertEqual(409, no_longer_unconfirmed.status_code)

    def test_tool_result_reconciliation_api_is_explicit_and_execution_free(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            with patch.dict(
                os.environ,
                {
                    "ECHOBOT_TRUSTED_USER_HEADER_ENABLED": "true",
                    "ECHOBOT_TRUSTED_USER_REQUIRED": "true",
                    "ECHOBOT_ADMIN_ALLOWLIST": (
                        "admin-a@example.test,admin-b@example.test"
                    ),
                    "ECHOBOT_OPERATOR_ALLOWLIST": "",
                },
                clear=False,
            ):
                app = create_app(
                    runtime_options=RuntimeOptions(
                        workspace=workspace,
                        no_skills=True,
                        no_memory=True,
                        no_heartbeat=True,
                    ),
                    channel_config_path=workspace / ".echobot" / "channels.json",
                    context_builder=build_approval_test_context,
                    tts_service_builder=build_test_tts_service,
                    asr_service_builder=build_test_asr_service,
                )

            admin_a = {DEFAULT_TRUSTED_USER_HEADER: "admin-a@example.test"}
            admin_b = {DEFAULT_TRUSTED_USER_HEADER: "admin-b@example.test"}
            ordinary_user = {DEFAULT_TRUSTED_USER_HEADER: "user@example.test"}
            admin_a_json = {**admin_a, "content-type": "application/json"}
            endpoint_template = (
                "/api/tool-approvals/{approval_id}/tool/reconcile-result"
            )
            verified_result = '{"recorded":"exact-original"}'
            with TestClient(app) as client:
                openapi = client.get("/openapi.json", headers=admin_a).json()
                operation = openapi["paths"][
                    "/api/tool-approvals/{approval_id}/tool/reconcile-result"
                ]["post"]
                self.assertIn("requestBody", operation)

                started = client.post(
                    "/api/chat",
                    headers=admin_a,
                    json={
                        "session_name": "tool-result-reconcile",
                        "prompt": "perform the write",
                        "route_mode": "force_agent",
                    },
                )
                self.assertEqual(200, started.status_code)
                job_id = started.json()["job_id"]
                job = client.get(f"/api/chat/jobs/{job_id}", headers=admin_a)
                for _ in range(100):
                    if job.json().get("status") == "waiting_for_approval":
                        break
                    time.sleep(0.01)
                    job = client.get(f"/api/chat/jobs/{job_id}", headers=admin_a)
                self.assertEqual("waiting_for_approval", job.json()["status"])
                approvals = client.get(
                    "/api/tool-approvals",
                    headers=admin_a,
                    params={"session_name": "tool-result-reconcile"},
                ).json()["approvals"]
                approval_id = approvals[0]["approval_id"]
                endpoint = endpoint_template.format(approval_id=approval_id)

                self.assertEqual(
                    403,
                    client.post(
                        endpoint,
                        headers=ordinary_user,
                        json={
                            "acknowledge_tool_result_is_verified": True,
                            "result_content": verified_result,
                        },
                    ).status_code,
                )
                self.assertEqual(
                    404,
                    client.post(
                        endpoint,
                        headers=admin_b,
                        json={
                            "acknowledge_tool_result_is_verified": True,
                            "result_content": verified_result,
                        },
                    ).status_code,
                )
                self.assertEqual(
                    415,
                    client.post(endpoint, headers=admin_a, content="{}").status_code,
                )
                self.assertEqual(
                    422,
                    client.post(
                        endpoint,
                        headers=admin_a_json,
                        json={
                            "acknowledge_tool_result_is_verified": False,
                            "result_content": verified_result,
                        },
                    ).status_code,
                )
                oversized_result = (
                    "SENSITIVE_TOOL_RESULT_SENTINEL" + "x" * (16 * 1024)
                )
                oversized = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={
                        "acknowledge_tool_result_is_verified": True,
                        "result_content": oversized_result,
                    },
                )
                self.assertEqual(422, oversized.status_code)
                self.assertNotIn(
                    "SENSITIVE_TOOL_RESULT_SENTINEL",
                    oversized.text,
                )
                self.assertEqual(
                    200,
                    client.post(
                        f"/api/tool-approvals/{approval_id}/approve",
                        headers=admin_a_json,
                    ).status_code,
                )

                user_runtime = asyncio.run(
                    app.state.runtime.for_user("admin-a@example.test")
                )
                agent_session_store = user_runtime.context.agent_session_store
                original_save_session = agent_session_store.save_session

                def fail_approved_tool_receipt(session):
                    markers = session.metadata.get("approved_tool_dispatches")
                    if isinstance(markers, dict) and approval_id in markers:
                        raise OSError("simulated unreceipted approved-tool result")
                    return original_save_session(session)

                with patch.object(
                    agent_session_store,
                    "save_session",
                    side_effect=fail_approved_tool_receipt,
                ):
                    failed_resume = client.post(
                        f"/api/tool-approvals/{approval_id}/resume",
                        headers=admin_a_json,
                    )
                self.assertEqual(409, failed_resume.status_code)
                write_tool = user_runtime.context.tool_registry_factory(
                    "tool-result-reconcile",
                    False,
                ).get("approval_api_write")
                provider = user_runtime.context.agent.provider
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(1, provider.calls)

                reconciled = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={
                        "acknowledge_tool_result_is_verified": True,
                        "result_content": verified_result,
                    },
                )
                self.assertEqual(200, reconciled.status_code)
                payload = reconciled.json()
                self.assertEqual("result_confirmed", payload["resolution"])
                self.assertTrue(payload["resume_required"])
                self.assertEqual("waiting_for_approval", payload["job"]["status"])
                self.assertEqual("execute-approved-tool", payload["step_id"])
                self.assertNotIn(verified_result, reconciled.text)
                self.assertIn(
                    "does not execute the approved tool",
                    payload["warning"]["message"],
                )
                self.assertIn("remain unknown", payload["warning"]["message"])
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(1, provider.calls)

                repeated = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={
                        "acknowledge_tool_result_is_verified": True,
                        "result_content": verified_result,
                    },
                )
                self.assertEqual(200, repeated.status_code)
                self.assertEqual(
                    payload["approved_tool_run_id"],
                    repeated.json()["approved_tool_run_id"],
                )
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(1, provider.calls)

                changed_result = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={
                        "acknowledge_tool_result_is_verified": True,
                        "result_content": '{"recorded":"different"}',
                    },
                )
                self.assertEqual(409, changed_result.status_code)

                resumed = client.post(
                    f"/api/tool-approvals/{approval_id}/resume",
                    headers=admin_a_json,
                )
                self.assertEqual(200, resumed.status_code)
                self.assertEqual("completed", resumed.json()["status"])
                self.assertEqual(1, len(write_tool.invocations))
                self.assertEqual(2, provider.calls)

                no_longer_reconcilable = client.post(
                    endpoint,
                    headers=admin_a_json,
                    json={
                        "acknowledge_tool_result_is_verified": True,
                        "result_content": verified_result,
                    },
                )
                self.assertEqual(409, no_longer_reconcilable.status_code)
