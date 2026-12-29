from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote
from unittest.mock import AsyncMock
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.channels import ChannelAddress
from echobot.memory import ScopedMemoryService, ScopedMemorySupport
from echobot.runtime.bootstrap import RuntimeOptions

from app_api_fixtures import (
    build_slow_ack_test_context,
    build_slow_agent_test_context,
    build_test_asr_service,
    build_test_context,
    make_chat_png_bytes,
    make_chat_text_bytes,
)


def _await_job(client: TestClient, job_id: str):
    """Wait for publication through the public API, even on a busy executor."""
    deadline = time.monotonic() + 5
    delay = 0.01
    while True:
        response = client.get(f"/api/chat/jobs/{job_id}")
        response.raise_for_status()
        status = response.json()["status"]
        if status != "running":
            return response
        if time.monotonic() >= deadline:
            raise AssertionError("Background job remained running after acknowledgement")
        time.sleep(delay)
        delay = min(0.1, 2 * delay)


class ChatApiTests(unittest.TestCase):
    def test_chat_endpoint_accepts_image_only_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                uploaded = client.post(
                    "/api/attachments/images",
                    files={
                        "file": (
                            "cat.png",
                            make_chat_png_bytes(),
                            "image/png",
                        )
                    },
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "vision",
                        "prompt": "",
                        "images": [
                            {
                                "attachment_id": uploaded.json()["attachment_id"],
                            }
                        ],
                    },
                )
                detail = client.get("/api/sessions/vision")

            self.assertEqual(200, uploaded.status_code)
            self.assertEqual(200, replied.status_code)
            self.assertEqual("pong", replied.json()["response"])
            self.assertEqual(200, detail.status_code)
            self.assertIsInstance(detail.json()["history"][0]["content"], list)
            self.assertTrue(
                detail.json()["history"][0]["content"][0]["image_url"]["url"].startswith("attachment://")
            )
            self.assertTrue(
                detail.json()["history"][0]["content"][0]["image_url"]["preview_url"].startswith(
                    "/api/attachments/",
                )
            )

    def test_chat_endpoint_ignores_images_when_vision_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                runtime = client.app.state.runtime
                runtime.context.supports_image_input = False
                uploaded = client.post(
                    "/api/attachments/images",
                    files={
                        "file": (
                            "cat.png",
                            make_chat_png_bytes(),
                            "image/png",
                        )
                    },
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "vision-off",
                        "prompt": "",
                        "images": [
                            {
                                "attachment_id": uploaded.json()["attachment_id"],
                            }
                        ],
                    },
                )
                detail = client.get("/api/sessions/vision-off")

            self.assertEqual(200, uploaded.status_code)
            self.assertEqual(200, replied.status_code)
            self.assertEqual("pong", replied.json()["response"])
            self.assertEqual(200, detail.status_code)
            self.assertEqual("", detail.json()["history"][0]["content"])

    def test_chat_endpoint_returns_structured_response_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                runtime = client.app.state.runtime
                session = runtime.context.session_store.load_or_create_session("demo")

                async def fake_run_prompt(*args, **kwargs):
                    del args, kwargs
                    return SimpleNamespace(
                        session=session,
                        response_text="Attached the report.",
                        response_content=[
                            {
                                "type": "text",
                                "text": "Attached the report.",
                            },
                            {
                                "type": "file_attachment",
                                "file_attachment": {
                                    "attachment_id": "file_demo",
                                    "name": "report.txt",
                                    "download_url": "/api/attachments/file_demo/content",
                                    "workspace_path": "report.txt",
                                    "content_type": "text/plain",
                                    "size_bytes": 5,
                                },
                            },
                        ],
                        delegated=False,
                        completed=True,
                        job_id=None,
                        status="completed",
                        role_name="default",
                        steps=1,
                        compressed_summary="",
                    )

                runtime.chat_service.run_prompt = fake_run_prompt
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "send the report",
                    },
                )

            self.assertEqual(200, replied.status_code)
            payload = replied.json()
            self.assertEqual("Attached the report.", payload["response"])
            self.assertIsInstance(payload["response_content"], list)
            self.assertEqual("text", payload["response_content"][0]["type"])
            self.assertEqual("file_attachment", payload["response_content"][1]["type"])

    def test_chat_endpoint_accepts_file_only_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                uploaded = client.post(
                    "/api/attachments/files",
                    files={
                        "file": (
                            "notes.txt",
                            make_chat_text_bytes(),
                            "text/plain",
                        )
                    },
                )
                upload_payload = uploaded.json()
                downloaded = client.get(upload_payload["download_url"])
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "files",
                        "prompt": "帮我看看这个文件是做什么的",
                        "files": [
                            {
                                "attachment_id": upload_payload["attachment_id"],
                            }
                        ],
                    },
                )
                detail = client.get("/api/sessions/files")

            self.assertEqual(200, uploaded.status_code)
            self.assertTrue(upload_payload["attachment_id"].startswith("file_"))
            self.assertEqual("text/plain", upload_payload["content_type"])
            self.assertTrue(upload_payload["download_url"].startswith("/api/attachments/"))
            self.assertTrue(upload_payload["workspace_path"].startswith(".echobot/attachments/files/file_"))
            self.assertTrue(upload_payload["workspace_path"].endswith(".txt"))

            self.assertEqual(200, downloaded.status_code)
            self.assertTrue(downloaded.headers["content-type"].startswith("text/plain"))
            self.assertEqual(make_chat_text_bytes(), downloaded.content)

            self.assertEqual(200, replied.status_code)
            self.assertEqual("pong", replied.json()["response"])
            self.assertEqual(200, detail.status_code)
            user_content = detail.json()["history"][0]["content"]
            self.assertIsInstance(user_content, list)
            self.assertEqual("text", user_content[0]["type"])
            self.assertEqual("帮我看看这个文件是做什么的", user_content[0]["text"])
            self.assertEqual("file_attachment", user_content[1]["type"])
            self.assertEqual("notes.txt", user_content[1]["file_attachment"]["name"])
            self.assertEqual(
                upload_payload["attachment_id"],
                user_content[1]["file_attachment"]["attachment_id"],
            )
            self.assertEqual(
                upload_payload["download_url"],
                user_content[1]["file_attachment"]["download_url"],
            )
            self.assertEqual(
                upload_payload["size_bytes"],
                user_content[1]["file_attachment"]["size_bytes"],
            )

    def test_chat_endpoint_rejects_wrong_attachment_type(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                uploaded = client.post(
                    "/api/attachments/files",
                    files={
                        "file": (
                            "notes.txt",
                            make_chat_text_bytes(),
                            "text/plain",
                        )
                    },
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "wrong-kind",
                        "prompt": "",
                        "images": [
                            {
                                "attachment_id": uploaded.json()["attachment_id"],
                            }
                        ],
                    },
                )

            self.assertEqual(200, uploaded.status_code)
            self.assertEqual(400, replied.status_code)
            self.assertIn("not an image", replied.json()["detail"])

    def test_chat_endpoint_keeps_chat_only_route_for_file_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                runtime = client.app.state.runtime
                runtime.context.tool_registry_factory = (
                    lambda *_args: SimpleNamespace(names=lambda: ["read_text_file"])
                )
                switched = client.put(
                    "/api/sessions/default/route-mode",
                    json={"route_mode": "chat_only"},
                )
                uploaded = client.post(
                    "/api/attachments/files",
                    files={
                        "file": (
                            "notes.txt",
                            make_chat_text_bytes(),
                            "text/plain",
                        )
                    },
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "default",
                        "prompt": "Please set a cron reminder",
                        "files": [
                            {
                                "attachment_id": uploaded.json()["attachment_id"],
                            }
                        ],
                    },
                )
                detail = client.get("/api/sessions/default")

            self.assertEqual(200, switched.status_code)
            self.assertEqual(200, uploaded.status_code)
            self.assertEqual(200, replied.status_code)
            self.assertFalse(replied.json()["delegated"])
            self.assertEqual("pong", replied.json()["response"])
            self.assertEqual(200, detail.status_code)
            self.assertEqual("chat_only", detail.json()["route_mode"])

    def test_route_mode_endpoint_and_chat_overrides_work(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                switched = client.put(
                    "/api/sessions/default/route-mode",
                    json={"route_mode": "chat_only"},
                )
                direct_reply = client.post(
                    "/api/chat",
                    json={
                        "session_name": "default",
                        "prompt": "Please set a cron reminder",
                    },
                )
                forced_reply = client.post(
                    "/api/chat",
                    json={
                        "session_name": "default",
                        "prompt": "ping",
                        "route_mode": "force_agent",
                    },
                )
                detail = client.get("/api/sessions/default")

            self.assertEqual(200, switched.status_code)
            self.assertEqual("chat_only", switched.json()["route_mode"])

            self.assertEqual(200, direct_reply.status_code)
            self.assertFalse(direct_reply.json()["delegated"])
            self.assertTrue(direct_reply.json()["completed"])
            self.assertEqual("pong", direct_reply.json()["response"])

            self.assertEqual(200, forced_reply.status_code)
            self.assertTrue(forced_reply.json()["delegated"])
            self.assertFalse(forced_reply.json()["completed"])
            self.assertEqual("working", forced_reply.json()["response"])
            self.assertTrue(forced_reply.json()["job_id"])

            self.assertEqual(200, detail.status_code)
            self.assertEqual("chat_only", detail.json()["route_mode"])

    def test_role_endpoints_support_crud_and_session_switch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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

            role_file = workspace / ".echobot" / "roles" / "helper-cat.md"

            with TestClient(app) as client:
                created = client.post(
                    "/api/roles",
                    json={
                        "name": "Helper Cat",
                        "prompt": "# Helper Cat\n\nStay concise.",
                    },
                )
                listed = client.get("/api/roles")
                detail = client.get("/api/roles/helper-cat")
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": "helper-cat"},
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "default",
                        "prompt": "ping",
                    },
                )
                deleted = client.delete("/api/roles/helper-cat")
                current = client.get("/api/sessions/current")
                listed_after_delete = client.get("/api/roles")

            self.assertEqual(200, created.status_code)
            self.assertEqual("helper-cat", created.json()["name"])
            self.assertTrue(created.json()["editable"])
            self.assertTrue(str(created.json()["source_path"]).endswith("helper-cat.md"))

            self.assertEqual(200, listed.status_code)
            self.assertEqual(["default", "helper-cat"], [item["name"] for item in listed.json()])

            self.assertEqual(200, detail.status_code)
            self.assertEqual("# Helper Cat\n\nStay concise.", detail.json()["prompt"])

            self.assertEqual(200, switched.status_code)
            self.assertEqual("helper-cat", switched.json()["role_name"])

            self.assertEqual(200, replied.status_code)
            self.assertEqual("helper-cat", replied.json()["role_name"])

            self.assertEqual(200, deleted.status_code)
            self.assertTrue(deleted.json()["deleted"])
            self.assertEqual("helper-cat", deleted.json()["name"])
            self.assertFalse(role_file.exists())

            self.assertEqual(200, current.status_code)
            self.assertEqual("default", current.json()["role_name"])

            self.assertEqual(200, listed_after_delete.status_code)
            self.assertEqual(["default"], [item["name"] for item in listed_after_delete.json()])

    def test_legacy_role_delete_uses_character_memory_and_settings_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                runtime = client.app.state.runtime
                memory_service = ScopedMemoryService(
                    workspace / ".echobot" / "memory" / "catalog.sqlite3",
                    owner_user_id="local",
                )
                runtime.context.memory_support = ScopedMemorySupport(
                    memory_service,
                    working_dir=workspace / ".echobot" / "memory",
                )
                created = client.post(
                    "/api/roles",
                    json={"name": "Legacy Host", "prompt": "Host prompt"},
                )
                runtime.character_profile_settings_service.set_emotion_maps(
                    "legacy-host",
                    [{"emotion": "happy", "expression": "smile"}],
                )
                memory = memory_service.create(
                    content="Old Character memory must not be inherited.",
                    scope_kind="character",
                    scope_key="legacy-host",
                    source_kind="manual",
                    source_ref="legacy-role-delete",
                    actor_user_id="local",
                    review_status="accepted",
                )

                deleted = client.delete("/api/roles/legacy-host")
                recreated = client.post(
                    "/api/roles",
                    json={"name": "Legacy Host", "prompt": "Fresh prompt"},
                )

                self.assertEqual(200, created.status_code)
                self.assertEqual(200, deleted.status_code)
                self.assertEqual(200, recreated.status_code)
                self.assertIsNotNone(
                    memory_service.get(memory.memory_id, include_inactive=True).deleted_at,
                )
                self.assertEqual(
                    [],
                    memory_service.list_entries(
                        scope_kind="character",
                        scope_key="legacy-host",
                    ),
                )
                self.assertEqual(
                    [],
                    runtime.character_profile_settings_service.emotion_maps_for_role(
                        "legacy-host",
                    ),
                )

    def test_session_endpoints_support_chinese_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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

            created_name = "项目讨论"
            renamed_name = "二号会话"

            with TestClient(app) as client:
                created = client.post("/api/sessions", json={"name": created_name})
                current = client.get("/api/sessions/current")
                detail = client.get(f"/api/sessions/{quote(created_name, safe='')}")
                renamed = client.patch(
                    f"/api/sessions/{quote(created_name, safe='')}",
                    json={"name": renamed_name},
                )
                renamed_detail = client.get(f"/api/sessions/{quote(renamed_name, safe='')}")

            self.assertEqual(200, created.status_code)
            self.assertEqual(created_name, created.json()["name"])
            self.assertTrue((workspace / ".echobot" / "sessions" / f"{renamed_name}.jsonl").exists())

            self.assertEqual(200, current.status_code)
            self.assertEqual(created_name, current.json()["name"])

            self.assertEqual(200, detail.status_code)
            self.assertEqual(created_name, detail.json()["name"])

            self.assertEqual(200, renamed.status_code)
            self.assertEqual(renamed_name, renamed.json()["name"])

            self.assertEqual(200, renamed_detail.status_code)
            self.assertEqual(renamed_name, renamed_detail.json()["name"])

    def test_role_endpoints_support_chinese_role_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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

            role_name = "助手猫娘"
            role_prompt = "# 助手猫娘\n\n用简洁中文回答。"
            role_path = quote(role_name, safe="")
            role_file = workspace / ".echobot" / "roles" / f"{role_name}.md"

            with TestClient(app) as client:
                created = client.post(
                    "/api/roles",
                    json={
                        "name": role_name,
                        "prompt": role_prompt,
                    },
                )
                detail = client.get(f"/api/roles/{role_path}")
                switched = client.put(
                    "/api/sessions/default/role",
                    json={"role_name": role_name},
                )
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "default",
                        "prompt": "ping",
                    },
                )
                deleted = client.delete(f"/api/roles/{role_path}")

            self.assertEqual(200, created.status_code)
            self.assertEqual(role_name, created.json()["name"])
            self.assertTrue(str(created.json()["source_path"]).endswith(f"{role_name}.md"))

            self.assertEqual(200, detail.status_code)
            self.assertEqual(role_prompt, detail.json()["prompt"])

            self.assertEqual(200, switched.status_code)
            self.assertEqual(role_name, switched.json()["role_name"])

            self.assertEqual(200, replied.status_code)
            self.assertEqual(role_name, replied.json()["role_name"])

            self.assertEqual(200, deleted.status_code)
            self.assertTrue(deleted.json()["deleted"])
            self.assertEqual(role_name, deleted.json()["name"])
            self.assertFalse(role_file.exists())

    def test_default_role_card_is_read_only_from_web_api(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                detail = client.get("/api/roles/default")
                updated = client.put(
                    "/api/roles/default",
                    json={"prompt": "# Default\n\nChanged."},
                )
                deleted = client.delete("/api/roles/default")

            self.assertEqual(200, detail.status_code)
            self.assertFalse(detail.json()["editable"])
            self.assertFalse(detail.json()["deletable"])
            self.assertEqual(400, updated.status_code)
            self.assertIn("Default role card cannot be modified", updated.json()["detail"])
            self.assertEqual(400, deleted.status_code)
            self.assertIn("Default role card cannot be modified", deleted.json()["detail"])

    def test_session_endpoint_can_rename_current_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                asr_service_builder=build_test_asr_service,
            )

            with TestClient(app) as client:
                client.post("/api/sessions", json={"name": "demo"})
                client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "ping",
                    },
                )

                renamed = client.patch("/api/sessions/demo", json={"name": "demo-renamed"})
                current = client.get("/api/sessions/current")
                renamed_detail = client.get("/api/sessions/demo-renamed")
                missing = client.get("/api/sessions/demo")

            self.assertEqual(200, renamed.status_code)
            self.assertEqual("demo-renamed", renamed.json()["name"])
            self.assertEqual(2, len(renamed.json()["history"]))
            self.assertEqual(200, current.status_code)
            self.assertEqual("demo-renamed", current.json()["name"])
            self.assertEqual(200, renamed_detail.status_code)
            self.assertEqual("demo-renamed", renamed_detail.json()["name"])
            self.assertEqual(404, missing.status_code)

    def test_delete_session_endpoint_removes_route_session_reference(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                asr_service_builder=build_test_asr_service,
            )

            route_key = "telegram__12345__deadbeef"

            with TestClient(app) as client:
                runtime = client.app.state.runtime
                route_session = runtime.route_session_store.create_session(
                    route_key,
                    title="Route chat",
                )
                runtime.context.session_store.load_or_create_session(
                    route_session.session_name,
                )
                runtime.context.agent_session_store.load_or_create_session(
                    route_session.session_name,
                )
                runtime.delivery_store.remember(
                    route_session.session_name,
                    ChannelAddress(channel="telegram", chat_id="12345"),
                    {"message_id": 9},
                )
                runtime.context.session_store.set_current_session(
                    route_session.session_name,
                )

                deleted = client.delete(
                    f"/api/sessions/{quote(route_session.session_name, safe='')}",
                )
                current_session = client.get("/api/sessions/current")

                replacement = runtime.route_session_store.get_current_session(route_key)

            self.assertEqual(200, deleted.status_code)
            self.assertTrue(deleted.json()["deleted"])
            self.assertNotEqual(route_session.session_name, replacement.session_name)
            self.assertFalse(
                (
                    workspace
                    / ".echobot"
                    / "sessions"
                    / f"{route_session.session_name}.jsonl"
                ).exists()
            )
            self.assertFalse(
                (
                    workspace
                    / ".echobot"
                    / "agent_sessions"
                    / f"{route_session.session_name}.jsonl"
                ).exists()
            )
            self.assertIsNone(
                runtime.delivery_store.get_session_target(route_session.session_name),
            )
            self.assertEqual(200, current_session.status_code)
            self.assertNotEqual(
                route_session.session_name,
                current_session.json()["name"],
            )

    def test_chat_endpoint_returns_job_for_agent_style_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )

                self.assertEqual(200, replied.status_code)
                payload = replied.json()
                self.assertTrue(payload["delegated"])
                self.assertFalse(payload["completed"])
                self.assertEqual("running", payload["status"])
                self.assertEqual("working", payload["response"])
                self.assertTrue(payload["job_id"])

                job_id = payload["job_id"]
                final = _await_job(client, job_id)

                assert final is not None
            self.assertEqual(200, final.status_code)
            self.assertEqual("completed", final.json()["status"])
            self.assertEqual("done", final.json()["response"])
            self.assertEqual("done", final.json()["response_content"])

    def test_chat_job_response_keeps_approval_and_user_input_distinct(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
            timestamp = "2026-08-03T00:00:00+00:00"
            pending_approval = {
                "approval_id": "approval-123",
                "tool_name": "shell",
                "api_key": "approval-payload-secret",
            }
            pending_user_input = {
                "prompt": "Choose a deployment target.",
                "choices": ["staging", "production"],
                "why_needed": "The target is required before continuing.",
            }
            unrelated_secret = "unrelated-provider-secret"
            jobs = {
                "approval-job": SimpleNamespace(
                    job_id="approval-job",
                    session_name="demo",
                    prompt="Deploy the release",
                    immediate_response="working",
                    role_name="default",
                    status="waiting_for_approval",
                    attempt=1,
                    retry_of_job_id=None,
                    final_response="Tool execution is waiting for operator approval.",
                    final_response_content="",
                    error="",
                    steps=2,
                    pending_user_input=None,
                    pending_approval=pending_approval,
                    created_at=timestamp,
                    started_at=timestamp,
                    finished_at="",
                    updated_at=timestamp,
                    provider_api_key=unrelated_secret,
                ),
                "input-job": SimpleNamespace(
                    job_id="input-job",
                    session_name="demo",
                    prompt="Deploy the release",
                    immediate_response="working",
                    role_name="default",
                    status="waiting_for_input",
                    attempt=1,
                    retry_of_job_id=None,
                    final_response="Choose a deployment target.",
                    final_response_content="",
                    error="",
                    steps=2,
                    pending_user_input=pending_user_input,
                    pending_approval=None,
                    created_at=timestamp,
                    started_at=timestamp,
                    finished_at="",
                    updated_at=timestamp,
                    provider_api_key=unrelated_secret,
                ),
            }

            with TestClient(app) as client:
                runtime = client.app.state.runtime
                runtime.chat_service.get_job = AsyncMock(
                    side_effect=lambda job_id: jobs.get(job_id),
                )
                approval_response = client.get("/api/chat/jobs/approval-job")
                input_response = client.get("/api/chat/jobs/input-job")

            self.assertEqual(200, approval_response.status_code)
            self.assertEqual(200, input_response.status_code)
            approval_payload = approval_response.json()
            input_payload = input_response.json()
            self.assertEqual("waiting_for_approval", approval_payload["status"])
            self.assertIn("pending_approval", approval_payload)
            self.assertEqual(
                {
                    "approval_id": "approval-123",
                    "tool_name": "shell",
                },
                approval_payload["pending_approval"],
            )
            self.assertIsNone(approval_payload["pending_user_input"])
            self.assertEqual("", approval_payload["finished_at"])
            self.assertEqual(pending_user_input, input_payload["pending_user_input"])
            self.assertIn("pending_approval", input_payload)
            self.assertIsNone(input_payload["pending_approval"])
            self.assertNotIn(
                unrelated_secret,
                approval_response.text + input_response.text,
            )
            self.assertNotIn("approval-payload-secret", approval_response.text)
            self.assertNotIn("provider_api_key", approval_payload)
            self.assertNotIn("provider_api_key", input_payload)

    def test_chat_endpoint_can_disable_agent_ack(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    delegated_ack_enabled=False,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_test_context,
            )

            with TestClient(app) as client:
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )

                self.assertEqual(200, replied.status_code)
                payload = replied.json()
                self.assertTrue(payload["delegated"])
                self.assertFalse(payload["completed"])
                self.assertEqual("running", payload["status"])
                self.assertEqual("", payload["response"])
                self.assertTrue(payload["job_id"])

                job_id = payload["job_id"]
                final = _await_job(client, job_id)

                detail = client.get("/api/sessions/demo")

            assert final is not None
            self.assertEqual(200, final.status_code)
            self.assertEqual("completed", final.json()["status"])
            self.assertEqual("done", final.json()["response"])
            self.assertEqual("done", final.json()["response_content"])
            self.assertEqual(200, detail.status_code)
            history_contents = [item["content"] for item in detail.json()["history"]]
            self.assertNotIn("working", history_contents)
            self.assertIn("done", history_contents)

    def test_chat_job_cancel_endpoint_stops_running_background_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_slow_agent_test_context,
            )

            with TestClient(app) as client:
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )

                self.assertEqual(200, replied.status_code)
                job_id = replied.json()["job_id"]
                self.assertTrue(job_id)

                cancelled = client.post(f"/api/chat/jobs/{job_id}/cancel")
                final = client.get(f"/api/chat/jobs/{job_id}")
                detail = client.get("/api/sessions/demo")

            self.assertEqual(200, cancelled.status_code)
            self.assertEqual("cancelled", cancelled.json()["status"])
            self.assertEqual(
                "后台任务已停止。",
                cancelled.json()["response"],
            )

            self.assertEqual(200, final.status_code)
            self.assertEqual("cancelled", final.json()["status"])
            self.assertEqual(
                "后台任务已停止。",
                final.json()["response"],
            )

            self.assertEqual(200, detail.status_code)
            history_contents = [item["content"] for item in detail.json()["history"]]
            self.assertIn("working", history_contents)
            self.assertIn("后台任务已停止。", history_contents)

    def test_chat_job_list_endpoint_returns_latest_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                first = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )
                self.assertEqual(200, first.status_code)
                first_job_id = first.json()["job_id"]
                first_job = _await_job(client, first_job_id)

                assert first_job is not None
                self.assertEqual("completed", first_job.json()["status"])
                second = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )
                jobs = client.get("/api/chat/jobs?session_name=demo&limit=10")

            self.assertEqual(200, second.status_code)
            self.assertEqual(200, jobs.status_code)
            payload = jobs.json()
            self.assertEqual(2, len(payload["jobs"]))
            self.assertEqual("demo", payload["jobs"][0]["session_name"])
            self.assertIn("prompt", payload["jobs"][0])
            self.assertIn("attempt", payload["jobs"][0])
            self.assertIn("started_at", payload["jobs"][0])

    def test_chat_job_retry_endpoint_starts_new_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_slow_agent_test_context,
            )

            with TestClient(app) as client:
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )
                original_job_id = replied.json()["job_id"]
                cancelled = client.post(f"/api/chat/jobs/{original_job_id}/cancel")
                retried = client.post(f"/api/chat/jobs/{original_job_id}/retry")

                self.assertEqual(200, cancelled.status_code)
                self.assertEqual(200, retried.status_code)
                self.assertNotEqual(original_job_id, retried.json()["job_id"])
                self.assertEqual("running", retried.json()["status"])

                retried_job_id = retried.json()["job_id"]
                final = _await_job(client, retried_job_id)

            assert final is not None
            self.assertEqual(200, final.status_code)
            self.assertEqual("completed", final.json()["status"])
            self.assertEqual(2, final.json()["attempt"])
            self.assertEqual(original_job_id, final.json()["retry_of_job_id"])

    def test_chat_job_trace_endpoint_returns_recorded_trace_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                replied = client.post(
                    "/api/chat",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                )

                self.assertEqual(200, replied.status_code)
                job_id = replied.json()["job_id"]
                self.assertTrue(job_id)

                trace_response = None
                for _ in range(100):
                    trace_response = client.get(f"/api/chat/jobs/{job_id}/trace")
                    payload = trace_response.json()
                    events = payload["events"]
                    if (
                        payload["status"] == "completed"
                        and events
                        and events[-1]["event"] == "turn_completed"
                    ):
                        break
                    time.sleep(0.01)

            assert trace_response is not None
            self.assertEqual(200, trace_response.status_code)
            payload = trace_response.json()
            self.assertEqual(job_id, payload["job_id"])
            self.assertEqual("completed", payload["status"])
            self.assertGreaterEqual(len(payload["events"]), 3)
            self.assertEqual("turn_started", payload["events"][0]["event"])
            self.assertEqual("assistant_message", payload["events"][1]["event"])
            self.assertEqual("turn_completed", payload["events"][-1]["event"])
            self.assertEqual(
                "pong",
                payload["events"][-1]["final_message"]["content"],
            )

    def test_chat_stream_endpoint_streams_roleplay_chunks_and_final_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                with client.stream(
                    "POST",
                    "/api/chat/stream",
                    json={
                        "session_name": "demo",
                        "prompt": "ping",
                    },
                ) as response:
                    lines = [
                        line if isinstance(line, str) else line.decode("utf-8")
                        for line in response.iter_lines()
                        if line
                    ]

            self.assertEqual(200, response.status_code)
            events = [json.loads(line) for line in lines]
            self.assertEqual("chunk", events[0]["type"])
            self.assertEqual("chunk", events[1]["type"])
            self.assertEqual("po", events[0]["delta"])
            self.assertEqual("ng", events[1]["delta"])
            self.assertEqual("done", events[-1]["type"])
            self.assertEqual("pong", events[-1]["response"])
            self.assertEqual("pong", events[-1]["response_content"])
            self.assertFalse(events[-1]["delegated"])
            self.assertTrue(events[-1]["completed"])

    def test_chat_stream_endpoint_streams_agent_ack_before_background_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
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
                with client.stream(
                    "POST",
                    "/api/chat/stream",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                ) as response:
                    lines = [
                        line if isinstance(line, str) else line.decode("utf-8")
                        for line in response.iter_lines()
                        if line
                    ]

                done_event = json.loads(lines[-1])
                final_job = _await_job(client, done_event["job_id"])

            self.assertEqual(200, response.status_code)
            events = [json.loads(line) for line in lines]
            self.assertEqual("chunk", events[0]["type"])
            self.assertEqual("done", done_event["type"])
            self.assertTrue(done_event["delegated"])
            self.assertFalse(done_event["completed"])
            self.assertEqual("working", done_event["response"])
            self.assertTrue(done_event["job_id"])

            assert final_job is not None
            self.assertEqual(200, final_job.status_code)
            self.assertEqual("completed", final_job.json()["status"])
            self.assertEqual("done", final_job.json()["response"])
            self.assertEqual("done", final_job.json()["response_content"])

    def test_chat_stream_disconnect_after_ack_still_runs_background_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            app = create_app(
                runtime_options=RuntimeOptions(
                    workspace=workspace,
                    no_tools=True,
                    no_skills=True,
                    no_memory=True,
                    no_heartbeat=True,
                ),
                channel_config_path=workspace / ".echobot" / "channels.json",
                context_builder=build_slow_ack_test_context,
            )

            with TestClient(app) as client:
                with client.stream(
                    "POST",
                    "/api/chat/stream",
                    json={
                        "session_name": "demo",
                        "prompt": "Please set a cron reminder",
                    },
                ) as response:
                    first_line = None
                    for line in response.iter_lines():
                        if not line:
                            continue
                        first_line = (
                            line
                            if isinstance(line, str)
                            else line.decode("utf-8")
                        )
                        break

                self.assertEqual(200, response.status_code)
                self.assertIsNotNone(first_line)
                first_event = json.loads(first_line)
                self.assertEqual("chunk", first_event["type"])
                self.assertEqual("working", first_event["delta"])

                detail = None
                for _ in range(30):
                    detail = client.get("/api/sessions/demo")
                    contents = [
                        item["content"]
                        for item in detail.json()["history"]
                    ]
                    if "done" in contents:
                        break
                    time.sleep(0.01)

            assert detail is not None
            self.assertEqual(200, detail.status_code)
            history_contents = [item["content"] for item in detail.json()["history"]]
            self.assertIn("working", history_contents)
            self.assertIn("done", history_contents)
