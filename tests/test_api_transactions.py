from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient
from echobot.app import create_app
from echobot.app.services.session_application import SessionApplicationService
from echobot.runtime.bootstrap import RuntimeOptions
from echobot.session_metadata import ChannelBindingConflictError
from echobot.app.routers.session_catalog import activate_llm_model

from app_api_fixtures import (
    build_slow_ack_test_context,
    build_test_context,
)


class TransactionApiTests(unittest.TestCase):
    def test_concurrent_session_channel_bindings_are_atomic(self) -> None:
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
                session_names = [f"race-{index}" for index in range(8)]
                for session_name in session_names:
                    response = client.post("/api/sessions", json={"name": session_name})
                    self.assertEqual(200, response.status_code)

                async def bind_concurrently():
                    runtime = client.app.state.runtime
                    return await asyncio.gather(
                        *(
                            SessionApplicationService(runtime).set_channel_binding(
                                session_name,
                                channel_type="telegram",
                                channel_integration_id="telegram",
                            )
                            for session_name in session_names
                        ),
                        return_exceptions=True,
                    )

                self.assertIsNotNone(client.portal)
                results = client.portal.call(bind_concurrently)
                listed = client.get("/api/sessions").json()

            successes = [result for result in results if not isinstance(result, Exception)]
            conflicts = [
                result
                for result in results
                if isinstance(result, ChannelBindingConflictError)
            ]
            bound = [
                item
                for item in listed
                if item["channel_integration_id"] == "telegram"
            ]
            self.assertEqual(1, len(successes))
            self.assertEqual(len(session_names) - 1, len(conflicts))
            self.assertEqual(1, len(bound))

    def test_concurrent_session_creation_with_same_channel_binding_is_atomic(self) -> None:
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
                session_names = [f"create-race-{index}" for index in range(8)]

                async def create_concurrently():
                    runtime = client.app.state.runtime
                    return await asyncio.gather(
                        *(
                            SessionApplicationService(runtime).create_session(
                                name=session_name,
                                channel_type="telegram",
                                channel_integration_id="telegram",
                            )
                            for session_name in session_names
                        ),
                        return_exceptions=True,
                    )

                self.assertIsNotNone(client.portal)
                results = client.portal.call(create_concurrently)
                listed = client.get("/api/sessions").json()

            successes = [result for result in results if not isinstance(result, Exception)]
            conflicts = [
                result
                for result in results
                if isinstance(result, ChannelBindingConflictError)
            ]
            bound = [
                item
                for item in listed
                if item["channel_integration_id"] == "telegram"
            ]
            self.assertEqual(1, len(successes))
            self.assertEqual(len(session_names) - 1, len(conflicts))
            self.assertEqual(1, len(bound))
            self.assertEqual(1, len(listed))

    def test_conversation_save_does_not_erase_concurrent_channel_binding(self) -> None:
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
                created = client.post("/api/sessions", json={"name": "write-race"})

                async def update_during_reply():
                    runtime = client.app.state.runtime
                    reply_task = asyncio.create_task(
                        runtime.chat_service.run_prompt_stream("WRITE-RACE", "hello"),
                    )
                    await asyncio.sleep(0.02)
                    await SessionApplicationService(runtime).set_channel_binding(
                        "write-race",
                        channel_type="discord",
                        channel_integration_id="discord-main",
                    )
                    await reply_task

                self.assertIsNotNone(client.portal)
                client.portal.call(update_during_reply)
                detail = client.get("/api/sessions/write-race")

            self.assertEqual(200, created.status_code)
            self.assertEqual(200, detail.status_code)
            self.assertEqual("discord", detail.json()["channel_type"])
            self.assertEqual("discord-main", detail.json()["channel_integration_id"])
            self.assertEqual(2, len(detail.json()["history"]))

    def test_conversation_save_and_session_rename_are_serialized(self) -> None:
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
                client.post("/api/sessions", json={"name": "rename-race"})

                async def rename_during_reply():
                    runtime = client.app.state.runtime
                    reply_task = asyncio.create_task(
                        runtime.chat_service.run_prompt_stream("rename-race", "hello"),
                    )
                    await asyncio.sleep(0.02)
                    renamed = await SessionApplicationService(runtime).rename_session(
                        "rename-race",
                        "renamed-race",
                    )
                    await reply_task
                    return renamed

                self.assertIsNotNone(client.portal)
                client.portal.call(rename_during_reply)
                old_detail = client.get("/api/sessions/rename-race")
                renamed_detail = client.get("/api/sessions/renamed-race")
                current = client.get("/api/sessions/current")

            self.assertEqual(404, old_detail.status_code)
            self.assertEqual(200, renamed_detail.status_code)
            self.assertEqual(2, len(renamed_detail.json()["history"]))
            self.assertEqual("renamed-race", current.json()["name"])

    def test_conversation_save_and_session_delete_are_serialized(self) -> None:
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
                client.post("/api/sessions", json={"name": "delete-race"})

                async def delete_during_reply():
                    runtime = client.app.state.runtime
                    reply_task = asyncio.create_task(
                        runtime.chat_service.run_prompt_stream("delete-race", "hello"),
                    )
                    await asyncio.sleep(0.02)
                    deleted = await SessionApplicationService(runtime).delete_session(
                        "delete-race",
                    )
                    await reply_task
                    return deleted

                self.assertIsNotNone(client.portal)
                deleted = client.portal.call(delete_during_reply)
                detail = client.get("/api/sessions/delete-race")

            self.assertTrue(deleted)
            self.assertEqual(404, detail.status_code)

    def test_queued_chat_does_not_recreate_renamed_session(self) -> None:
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
                client.post("/api/sessions", json={"name": "queued-rename"})

                async def queue_rename_before_chat():
                    runtime = client.app.state.runtime
                    lock = await runtime.context.coordinator.session_lock(
                        "queued-rename",
                    )
                    await lock.acquire()
                    try:
                        rename_task = asyncio.create_task(
                            SessionApplicationService(runtime).rename_session(
                                "queued-rename",
                                "renamed-queue",
                            ),
                        )
                        await asyncio.sleep(0)
                        reply_task = asyncio.create_task(
                            runtime.chat_service.run_prompt_stream(
                                "queued-rename",
                                "hello",
                            ),
                        )
                        await asyncio.sleep(0.02)
                    finally:
                        lock.release()
                    return await asyncio.gather(
                        rename_task,
                        reply_task,
                        return_exceptions=True,
                    )

                self.assertIsNotNone(client.portal)
                renamed, reply = client.portal.call(queue_rename_before_chat)
                old_detail = client.get("/api/sessions/queued-rename")
                renamed_detail = client.get("/api/sessions/renamed-queue")

            self.assertFalse(isinstance(renamed, Exception))
            self.assertIsInstance(reply, RuntimeError)
            self.assertEqual(404, old_detail.status_code)
            self.assertEqual(200, renamed_detail.status_code)
            self.assertEqual(0, len(renamed_detail.json()["history"]))

    def test_queued_chat_does_not_recreate_deleted_session(self) -> None:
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
                client.post("/api/sessions", json={"name": "queued-delete"})

                async def queue_delete_before_chat():
                    runtime = client.app.state.runtime
                    lock = await runtime.context.coordinator.session_lock(
                        "queued-delete",
                    )
                    await lock.acquire()
                    try:
                        delete_task = asyncio.create_task(
                            SessionApplicationService(runtime).delete_session(
                                "queued-delete",
                            ),
                        )
                        await asyncio.sleep(0)
                        reply_task = asyncio.create_task(
                            runtime.chat_service.run_prompt_stream(
                                "queued-delete",
                                "hello",
                            ),
                        )
                        await asyncio.sleep(0.02)
                    finally:
                        lock.release()
                    return await asyncio.gather(
                        delete_task,
                        reply_task,
                        return_exceptions=True,
                    )

                self.assertIsNotNone(client.portal)
                deleted, reply = client.portal.call(queue_delete_before_chat)
                detail = client.get("/api/sessions/queued-delete")

            self.assertTrue(deleted)
            self.assertIsInstance(reply, RuntimeError)
            self.assertEqual(404, detail.status_code)

    def test_role_change_channel_conflict_does_not_partially_update_session(self) -> None:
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
                character = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Telegram Host",
                        "prompt": "# Telegram Host",
                        "default_channel_type": "telegram",
                        "default_channel_integration_id": "telegram",
                    },
                )
                bound = client.post(
                    "/api/sessions",
                    json={
                        "name": "bound-stage",
                        "channel_type": "telegram",
                        "channel_integration_id": "telegram",
                    },
                )
                created = client.post(
                    "/api/sessions",
                    json={"name": "unbound-session"},
                )
                rejected = client.put(
                    "/api/sessions/unbound-session/role",
                    json={"role_name": "telegram-host"},
                )
                detail = client.get("/api/sessions/unbound-session")

            self.assertEqual(200, character.status_code)
            self.assertEqual(200, bound.status_code)
            self.assertEqual(200, created.status_code)
            self.assertEqual(409, rejected.status_code)
            self.assertEqual("default", detail.json()["role_name"])
            self.assertEqual("", detail.json()["channel_type"])
            self.assertEqual("", detail.json()["channel_integration_id"])

    def test_rejected_role_change_does_not_create_missing_session(self) -> None:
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
                character = client.post(
                    "/api/character-profiles",
                    json={
                        "name": "Telegram Owner",
                        "prompt": "# Telegram Owner",
                        "default_channel_type": "telegram",
                        "default_channel_integration_id": "telegram",
                    },
                )
                bound = client.post(
                    "/api/sessions",
                    json={
                        "name": "telegram-owner",
                        "channel_type": "telegram",
                        "channel_integration_id": "telegram",
                    },
                )
                rejected = client.put(
                    "/api/sessions/missing-session/role",
                    json={"role_name": "telegram-owner"},
                )
                missing = client.get("/api/sessions/missing-session")

            self.assertEqual(200, character.status_code)
            self.assertEqual(200, bound.status_code)
            self.assertEqual(409, rejected.status_code)
            self.assertEqual(404, missing.status_code)

    def test_failed_session_creation_rolls_back_new_session(self) -> None:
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
                role = client.post(
                    "/api/roles",
                    json={"name": "profile-failure", "prompt": "# Profile failure"},
                )
                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=AsyncMock(side_effect=ValueError("profile apply failed")),
                ):
                    rejected = client.post(
                        "/api/sessions",
                        json={
                            "name": "partial-create",
                            "role_name": "profile-failure",
                        },
                    )
                sessions = client.get("/api/sessions")

            self.assertEqual(200, role.status_code)
            self.assertEqual(400, rejected.status_code)
            self.assertNotIn(
                "partial-create",
                [item["name"] for item in sessions.json()],
            )

    def test_failed_role_apply_rolls_back_implicitly_created_session(self) -> None:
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
                client.post(
                    "/api/roles",
                    json={"name": "role-failure", "prompt": "# Role failure"},
                )
                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=AsyncMock(side_effect=ValueError("profile apply failed")),
                ):
                    rejected = client.put(
                        "/api/sessions/implicit-session/role",
                        json={"role_name": "role-failure"},
                    )
                missing = client.get("/api/sessions/implicit-session")

            self.assertEqual(400, rejected.status_code)
            self.assertEqual(404, missing.status_code)

    def test_failed_role_apply_cannot_overwrite_newer_successful_role(self) -> None:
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
                for role_name in ("role-a", "role-b"):
                    created = client.post(
                        "/api/roles",
                        json={"name": role_name, "prompt": f"# {role_name}"},
                    )
                    self.assertEqual(200, created.status_code)
                client.post("/api/sessions", json={"name": "role-race"})
                first_apply_started = asyncio.Event()
                release_first_apply = asyncio.Event()

                async def controlled_apply(_runtime, role_name):
                    if role_name == "role-a":
                        first_apply_started.set()
                        await release_first_apply.wait()
                        raise ValueError("role-a profile failed")
                    return None

                async def race_role_updates():
                    runtime = client.app.state.runtime
                    session_app = SessionApplicationService(runtime)
                    first = asyncio.create_task(
                        session_app.set_role("role-race", "role-a"),
                    )
                    await first_apply_started.wait()
                    second = asyncio.create_task(
                        session_app.set_role("role-race", "role-b"),
                    )
                    await asyncio.sleep(0.02)
                    release_first_apply.set()
                    return await asyncio.gather(first, second, return_exceptions=True)

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=controlled_apply,
                ):
                    self.assertIsNotNone(client.portal)
                    first, second = client.portal.call(race_role_updates)
                detail = client.get("/api/sessions/role-race")

            self.assertIsInstance(first, ValueError)
            self.assertFalse(isinstance(second, Exception))
            self.assertEqual("role-b", detail.json()["role_name"])

    def test_failed_session_create_restores_current_session_and_runtime_profile(
        self,
    ) -> None:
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
                client.post("/api/sessions", json={"name": "anchor"})
                client.put("/api/sessions/current", json={"name": "anchor"})
                client.post(
                    "/api/roles",
                    json={"name": "profile-b", "prompt": "# Profile B"},
                )
                runtime = client.app.state.runtime
                runtime.model_profile_service.set_role_binding("profile-b", "b")
                apply_profile = AsyncMock(
                    side_effect=[ValueError("profile apply failed"), None],
                )
                with patch.object(runtime, "apply_model_profile", new=apply_profile):
                    rejected = client.post(
                        "/api/sessions",
                        json={"name": "failed-create", "role_name": "profile-b"},
                    )
                current = client.get("/api/sessions/current")
                missing = client.get("/api/sessions/failed-create")
                profile_state = runtime.model_profile_service.list_profiles()

            self.assertEqual(400, rejected.status_code)
            self.assertEqual("anchor", current.json()["name"])
            self.assertEqual(404, missing.status_code)
            self.assertEqual("a", profile_state["active_profile_id"])
            self.assertEqual(2, apply_profile.await_count)
            self.assertEqual(
                "a",
                apply_profile.await_args_list[-1].args[0]["profile_id"],
            )

    def test_failed_set_role_restores_current_session_and_runtime_profile(self) -> None:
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
                client.post("/api/sessions", json={"name": "anchor"})
                client.post("/api/sessions", json={"name": "role-target"})
                client.put("/api/sessions/current", json={"name": "anchor"})
                client.post(
                    "/api/roles",
                    json={"name": "profile-b", "prompt": "# Profile B"},
                )
                runtime = client.app.state.runtime
                runtime.model_profile_service.set_role_binding("profile-b", "b")
                apply_profile = AsyncMock(
                    side_effect=[ValueError("profile apply failed"), None],
                )
                with patch.object(runtime, "apply_model_profile", new=apply_profile):
                    rejected = client.put(
                        "/api/sessions/role-target/role",
                        json={"role_name": "profile-b"},
                    )
                current = client.get("/api/sessions/current")
                target = client.get("/api/sessions/role-target")
                profile_state = runtime.model_profile_service.list_profiles()

            self.assertEqual(400, rejected.status_code)
            self.assertEqual("anchor", current.json()["name"])
            self.assertEqual("default", target.json()["role_name"])
            self.assertEqual("a", profile_state["active_profile_id"])
            self.assertEqual(2, apply_profile.await_count)
            self.assertEqual(
                "a",
                apply_profile.await_args_list[-1].args[0]["profile_id"],
            )

    def test_failed_session_create_preserves_newer_chat_current_pointer(self) -> None:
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
                client.post("/api/sessions", json={"name": "pointer-anchor"})
                client.put(
                    "/api/sessions/current",
                    json={"name": "pointer-anchor"},
                )
                client.post(
                    "/api/roles",
                    json={"name": "pointer-role", "prompt": "# Pointer role"},
                )
                apply_started = asyncio.Event()
                release_apply = asyncio.Event()

                async def fail_after_newer_chat(_runtime, _role_name):
                    apply_started.set()
                    await release_apply.wait()
                    raise ValueError("profile apply failed")

                async def run_race():
                    runtime = client.app.state.runtime
                    create_task = asyncio.create_task(
                        SessionApplicationService(runtime).create_session(
                            name="failed-create-pointer",
                            role_name="pointer-role",
                        ),
                    )
                    await apply_started.wait()
                    await runtime.chat_service.run_prompt_stream(
                        "newer-chat-pointer",
                        "hello",
                    )
                    release_apply.set()
                    return await asyncio.gather(create_task, return_exceptions=True)

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=fail_after_newer_chat,
                ):
                    self.assertIsNotNone(client.portal)
                    result = client.portal.call(run_race)[0]
                current = client.get("/api/sessions/current")
                missing = client.get("/api/sessions/failed-create-pointer")

            self.assertIsInstance(result, ValueError)
            self.assertEqual("newer-chat-pointer", current.json()["name"])
            self.assertEqual(404, missing.status_code)

    def test_failed_set_role_preserves_newer_chat_current_pointer(self) -> None:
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
                client.post("/api/sessions", json={"name": "pointer-anchor"})
                client.post("/api/sessions", json={"name": "pointer-target"})
                client.put(
                    "/api/sessions/current",
                    json={"name": "pointer-anchor"},
                )
                client.post(
                    "/api/roles",
                    json={"name": "pointer-role", "prompt": "# Pointer role"},
                )
                apply_started = asyncio.Event()
                release_apply = asyncio.Event()

                async def fail_after_newer_chat(_runtime, _role_name):
                    apply_started.set()
                    await release_apply.wait()
                    raise ValueError("profile apply failed")

                async def run_race():
                    runtime = client.app.state.runtime
                    role_task = asyncio.create_task(
                        SessionApplicationService(runtime).set_role(
                            "pointer-target",
                            "pointer-role",
                        ),
                    )
                    await apply_started.wait()
                    await runtime.chat_service.run_prompt_stream(
                        "newer-chat-pointer",
                        "hello",
                    )
                    release_apply.set()
                    return await asyncio.gather(role_task, return_exceptions=True)

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=fail_after_newer_chat,
                ):
                    self.assertIsNotNone(client.portal)
                    result = client.portal.call(run_race)[0]
                current = client.get("/api/sessions/current")
                target = client.get("/api/sessions/pointer-target")

            self.assertIsInstance(result, ValueError)
            self.assertEqual("newer-chat-pointer", current.json()["name"])
            self.assertEqual("default", target.json()["role_name"])

    def test_failed_session_create_serializes_same_session_chat(self) -> None:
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
                client.post("/api/sessions", json={"name": "anchor"})
                client.post(
                    "/api/roles",
                    json={"name": "create-race-role", "prompt": "# Create race"},
                )
                apply_started = asyncio.Event()
                release_apply = asyncio.Event()

                async def controlled_failure(_runtime, _role_name):
                    apply_started.set()
                    await release_apply.wait()
                    raise ValueError("profile apply failed")

                async def run_race():
                    runtime = client.app.state.runtime
                    create_task = asyncio.create_task(
                        SessionApplicationService(runtime).create_session(
                            name="same-session-create-race",
                            role_name="create-race-role",
                        ),
                    )
                    await apply_started.wait()
                    chat_task = asyncio.create_task(
                        runtime.chat_service.run_prompt_stream(
                            "same-session-create-race",
                            "hello",
                        ),
                    )
                    await asyncio.sleep(0.02)
                    release_apply.set()
                    return await asyncio.gather(
                        create_task,
                        chat_task,
                        return_exceptions=True,
                    )

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=controlled_failure,
                ):
                    self.assertIsNotNone(client.portal)
                    create_result, chat_result = client.portal.call(run_race)
                missing = client.get("/api/sessions/same-session-create-race")

            self.assertIsInstance(create_result, ValueError)
            self.assertIsInstance(chat_result, RuntimeError)
            self.assertEqual(404, missing.status_code)

    def test_failed_set_role_rejects_same_name_pointer_aba(self) -> None:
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
                client.post("/api/sessions", json={"name": "aba-anchor"})
                client.post("/api/sessions", json={"name": "aba-target"})
                client.put("/api/sessions/current", json={"name": "aba-anchor"})
                client.post(
                    "/api/roles",
                    json={"name": "aba-role", "prompt": "# ABA role"},
                )
                apply_started = asyncio.Event()
                release_apply = asyncio.Event()

                async def controlled_failure(_runtime, _role_name):
                    apply_started.set()
                    await release_apply.wait()
                    raise ValueError("profile apply failed")

                async def run_race():
                    runtime = client.app.state.runtime
                    role_task = asyncio.create_task(
                        SessionApplicationService(runtime).set_role(
                            "aba-target",
                            "aba-role",
                        ),
                    )
                    await apply_started.wait()
                    # Bypass the Gateway lifecycle lock to model an external
                    # pointer ABA while the role transaction is in flight.
                    runtime.context.session_store.set_current_session("aba-target")
                    release_apply.set()
                    return await asyncio.gather(role_task, return_exceptions=True)

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=controlled_failure,
                ):
                    self.assertIsNotNone(client.portal)
                    role_result = client.portal.call(run_race)[0]
                current = client.get("/api/sessions/current")

            self.assertIsInstance(role_result, ValueError)
            self.assertEqual("aba-target", current.json()["name"])

    def test_failed_set_role_preserves_newer_runtime_profile(self) -> None:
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
                client.post("/api/sessions", json={"name": "profile-race"})
                client.post(
                    "/api/roles",
                    json={"name": "profile-race-role", "prompt": "# Profile race"},
                )
                runtime = client.app.state.runtime
                apply_started = asyncio.Event()
                release_apply = asyncio.Event()

                async def controlled_failure(_runtime, _role_name):
                    apply_started.set()
                    await release_apply.wait()
                    raise ValueError("profile apply failed")

                async def run_race():
                    role_task = asyncio.create_task(
                        SessionApplicationService(runtime).set_role(
                            "profile-race",
                            "profile-race-role",
                        ),
                    )
                    await apply_started.wait()
                    runtime.model_profile_service.activate_profile("b")
                    newer_profile = runtime.model_profile_service.get_profile_for_runtime(
                        "b",
                    )
                    await runtime.apply_model_profile(newer_profile)
                    release_apply.set()
                    return await asyncio.gather(role_task, return_exceptions=True)

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=controlled_failure,
                ):
                    self.assertIsNotNone(client.portal)
                    role_result = client.portal.call(run_race)[0]
                profile_state = runtime.model_profile_service.list_profiles()

            self.assertIsInstance(role_result, ValueError)
            self.assertEqual("b", profile_state["active_profile_id"])
            self.assertEqual("b", runtime.last_applied_model_profile["profile_id"])

    def test_llm_activation_is_atomic_with_failed_role_rollback(self) -> None:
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
                client.post("/api/sessions", json={"name": "activation-race"})
                client.post(
                    "/api/roles",
                    json={"name": "activation-role", "prompt": "# Activation role"},
                )
                runtime = client.app.state.runtime
                role_apply_started = asyncio.Event()
                release_role_failure = asyncio.Event()
                activation_pre_apply = asyncio.Event()
                release_activation_apply = asyncio.Event()
                original_apply = runtime.apply_model_profile
                blocked_activation = False

                async def controlled_role_failure(_runtime, _role_name):
                    role_apply_started.set()
                    await release_role_failure.wait()
                    raise ValueError("profile apply failed")

                async def delayed_apply(profile):
                    nonlocal blocked_activation
                    if profile.get("profile_id") == "b" and not blocked_activation:
                        blocked_activation = True
                        activation_pre_apply.set()
                        await release_activation_apply.wait()
                    await original_apply(profile)

                async def run_race():
                    runtime.apply_model_profile = delayed_apply
                    try:
                        role_task = asyncio.create_task(
                            SessionApplicationService(runtime).set_role(
                                "activation-race",
                                "activation-role",
                            ),
                        )
                        await role_apply_started.wait()
                        activation_task = asyncio.create_task(
                            activate_llm_model(
                                "b",
                                runtime=runtime,
                                _admin_user="admin",
                            ),
                        )
                        await activation_pre_apply.wait()
                        release_role_failure.set()
                        await asyncio.sleep(0.02)
                        release_activation_apply.set()
                        return await asyncio.gather(
                            role_task,
                            activation_task,
                            return_exceptions=True,
                        )
                    finally:
                        runtime.apply_model_profile = original_apply

                with patch(
                    "echobot.app.services.session_application.apply_runtime_profile_for_role",
                    new=controlled_role_failure,
                ):
                    self.assertIsNotNone(client.portal)
                    role_result, activation_result = client.portal.call(run_race)
                profile_state = runtime.llm_model_service.list_models()

            self.assertIsInstance(role_result, ValueError)
            self.assertNotIsInstance(activation_result, BaseException)
            self.assertEqual("b", profile_state["active_model_id"])
            self.assertEqual("b", runtime.last_applied_model_profile["profile_id"])
