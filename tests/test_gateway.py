from __future__ import annotations

import asyncio
import json
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import echobot.channels.config as channel_config_module
from echobot import AgentCore, AgentRunResult, LLMMessage, LLMResponse, ToolCall
from echobot.attachments import AttachmentStore
from echobot.channels import (
    ChannelAddress,
    InboundMessage,
    MessageBus,
    OutboundMessage,
    load_channels_config,
    save_channels_config,
)
from echobot.gateway import (
    DeliveryStore,
    GatewayRuntime,
    GatewaySessionService,
    RouteSessionStore,
    SessionDeletionJournal,
    SessionDeletionJournalError,
    SessionDeletionPendingError,
    trusted_shared_session_metadata,
)
from echobot.gateway.egress_policy import EGRESS_SESSION_METADATA_KEY
from echobot.app.services.roles import RoleService
from echobot.concurrency import AsyncReentrantLock
from echobot.orchestration import (
    ConversationCoordinator,
    ConversationTurnRuntime,
    DecisionEngine,
    RoleCardRegistry,
    RoleplayEngine,
    role_name_from_metadata,
    set_role_name,
)
from echobot.providers.base import LLMProvider
from echobot.session_policy import SessionExecutionPolicy
from echobot.runtime.bootstrap import RuntimeContext
from echobot.runtime.session_service import SessionLifecycleService
from echobot.runtime.settings import RuntimeConfigSnapshot, RuntimeControls
from echobot.runtime.session_runner import SessionAgentRunner, SessionRunResult
from echobot.runtime.sessions import SessionStore
from echobot.scheduling.cron import CronJob, CronPayload, CronSchedule, CronService


class FakeProvider(LLMProvider):
    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del tools, tool_choice, temperature, max_tokens
        system_text = "\n".join(
            message.content_text
            for message in messages
            if getattr(message, "role", "") == "system"
        )
        user_text = messages[-1].content_text if messages else ""
        if "The system decided this request needs the full agent" in system_text:
            content = "working"
        elif user_text.startswith("A cron reminder or task was scheduled for later."):
            content = "scheduled-visible"
        elif user_text.startswith("A scheduled reminder or task is due now."):
            content = "due-visible"
        elif user_text.startswith("The full agent finished the task."):
            content = "done"
        elif user_text.startswith("The full agent failed while handling the task."):
            content = "failed"
        else:
            content = "pong"
        return LLMResponse(
            message=LLMMessage(role="assistant", content=content),
            model="fake-model",
        )


class FakeCronSetupRunner:
    async def run_prompt(
        self,
        session_name: str,
        prompt: str,
        *,
        image_urls=None,
        file_attachments=None,
        scheduled_context: bool = False,
        transient_system_messages=None,
        temperature=None,
        max_tokens=None,
        trace_run_id=None,
        execution_context=None,
        provider=None,
    ) -> SessionRunResult:
        del (
            image_urls,
            file_attachments,
            scheduled_context,
            transient_system_messages,
            temperature,
            max_tokens,
            trace_run_id,
            execution_context,
            provider,
        )
        tool_call = ToolCall(
            id="cron_add_1",
            name="cron",
            arguments=(
                '{"action":"add","content":"该去开会了！",'
                '"task_type":"text","delay_seconds":120}'
            ),
        )
        final_message = LLMMessage(
            role="assistant",
            content='已为您设置了一个2分钟后的会议提醒！2分钟后您会收到"该去开会了！"的消息提醒。',
        )
        new_messages = [
            LLMMessage(role="user", content=prompt),
            LLMMessage(
                role="assistant",
                content="我来为您设置一个2分钟后的会议提醒。",
                tool_calls=[tool_call],
            ),
            LLMMessage(
                role="tool",
                content=(
                    '{"ok":true,"result":{"created":true,"job":{"id":"job_1",'
                    '"name":"该去开会了！","enabled":true,'
                    '"schedule":"at 2030-01-01T09:00:00+08:00",'
                    '"payload_kind":"text","session_name":"'
                    + session_name
                    + '","next_run_at":"2030-01-01T09:00:00+08:00"}}}'
                ),
                tool_call_id=tool_call.id,
            ),
            final_message,
        ]
        return SessionRunResult(
            session=None,
            agent_result=AgentRunResult(
                response=LLMResponse(message=final_message, model="fake-model"),
                new_messages=new_messages,
                history=new_messages,
                steps=2,
            ),
        )


def build_test_runtime(
    workspace: Path,
    *,
    delegated_ack_enabled: bool = True,
) -> tuple[RuntimeContext, SessionStore]:
    agent = AgentCore(FakeProvider())
    session_store = SessionStore(workspace / "sessions")
    agent_session_store = SessionStore(workspace / "agent_sessions")
    session_runner = SessionAgentRunner(agent, agent_session_store)
    role_registry = RoleCardRegistry.discover(project_root=workspace)
    coordinator = ConversationCoordinator(
        session_store=session_store,
        agent_runner=session_runner,
        decision_engine=DecisionEngine(),
        roleplay_engine=RoleplayEngine(AgentCore(FakeProvider()), role_registry),
        role_registry=role_registry,
        delegated_ack_enabled=delegated_ack_enabled,
    )
    context = RuntimeContext(
        workspace=workspace,
        attachment_store=AttachmentStore(workspace / "attachments"),
        supports_image_input=True,
        agent=agent,
        session_store=session_store,
        agent_session_store=agent_session_store,
        session=None,
        tool_registry=None,
        skill_registry=None,
        cron_service=CronService(workspace / "cron" / "jobs.json"),
        heartbeat_service=None,
        session_runner=session_runner,
        coordinator=coordinator,
        role_registry=role_registry,
        memory_support=None,
        heartbeat_file_path=workspace / "HEARTBEAT.md",
        heartbeat_interval_seconds=60,
        tool_registry_factory=lambda *_args: None,
        runtime_controls=RuntimeControls(),
        default_runtime_config=RuntimeConfigSnapshot(),
    )
    return context, session_store


def build_test_gateway(context: RuntimeContext, bus: MessageBus, **kwargs):
    async def resolve_policy(_session_name: str) -> SessionExecutionPolicy:
        return SessionExecutionPolicy()

    async def resolve_turn_runtime(
        _session_name: str,
    ) -> ConversationTurnRuntime:
        return ConversationTurnRuntime(
            agent_provider=context.agent.provider,
            policy=SessionExecutionPolicy(),
        )

    kwargs.setdefault("session_policy_resolver", resolve_policy)
    kwargs.setdefault("scheduled_turn_runtime_resolver", resolve_turn_runtime)
    return GatewayRuntime(context, bus, **kwargs)


def make_inbound(
    text: str,
    *,
    message_id: int | str = 1,
    channel: str = "telegram",
    chat_id: str = "12345",
    user_id: str | None = None,
    image_urls: list[str] | None = None,
    files: list[dict[str, str]] | None = None,
) -> InboundMessage:
    return InboundMessage(
        address=ChannelAddress(channel=channel, chat_id=chat_id, user_id=user_id),
        sender_id="u1",
        text=text,
        image_urls=list(image_urls or []),
        files=list(files or []),
        metadata={"message_id": message_id},
    )


class ChannelConfigTests(unittest.TestCase):
    def test_load_channels_config_creates_default_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"

            config = load_channels_config(config_path)

            self.assertFalse(config.console.enabled)
            self.assertFalse(config.telegram.enabled)
            self.assertFalse(config.discord.enabled)
            self.assertFalse(config.qq.enabled)
            self.assertTrue(config_path.exists())
            text = config_path.read_text(encoding="utf-8")
            self.assertIn('"telegram"', text)
            self.assertIn('"discord"', text)
            self.assertIn('"qq"', text)
            self.assertFalse(
                config_path.with_name("channel_secrets.json").exists()
            )

    def test_legacy_inline_secret_is_migrated_on_next_save(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            config_path.write_text(
                json.dumps(
                    {
                        "telegram": {
                            "enabled": False,
                            "bot_token": "legacy-telegram-secret",
                        }
                    }
                ),
                encoding="utf-8",
            )

            config = load_channels_config(config_path)
            self.assertEqual(
                "legacy-telegram-secret",
                config.telegram.bot_token,
            )

            from echobot.channels import save_channels_config

            save_channels_config(config, config_path)

            public_payload = config_path.read_text(encoding="utf-8")
            secret_path = config_path.with_name("channel_secrets.json")
            self.assertNotIn("legacy-telegram-secret", public_payload)
            self.assertEqual(0o600, stat.S_IMODE(secret_path.stat().st_mode))
            self.assertEqual(
                "legacy-telegram-secret",
                json.loads(secret_path.read_text(encoding="utf-8"))[
                    "telegram.bot_token"
                ],
            )
            self.assertEqual(
                "legacy-telegram-secret",
                load_channels_config(config_path).telegram.bot_token,
            )

    def test_conflicting_inline_and_secret_store_values_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            config_path.write_text(
                json.dumps(
                    {"telegram": {"bot_token": "inline-secret-value"}}
                ),
                encoding="utf-8",
            )
            secret_path = config_path.with_name("channel_secrets.json")
            secret_path.write_text(
                json.dumps(
                    {"telegram.bot_token": "stored-secret-value"}
                ),
                encoding="utf-8",
            )
            secret_path.chmod(0o600)

            with self.assertRaisesRegex(
                ValueError,
                "conflicting sources",
            ) as raised:
                load_channels_config(config_path)

            message = str(raised.exception)
            self.assertNotIn("inline-secret-value", message)
            self.assertNotIn("stored-secret-value", message)

    def test_secret_store_value_survives_missing_public_channel_section(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            config_path.write_text("{}", encoding="utf-8")
            secret_path = config_path.with_name("channel_secrets.json")
            secret_path.write_text(
                json.dumps({"telegram.bot_token": "stored-secret-value"}),
                encoding="utf-8",
            )
            secret_path.chmod(0o600)

            config = load_channels_config(config_path)

            self.assertFalse(config.telegram.enabled)
            self.assertEqual("stored-secret-value", config.telegram.bot_token)

    def test_public_write_failure_restores_previous_secret_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            secret_path = config_path.with_name("channel_secrets.json")
            config = load_channels_config(config_path)
            config.telegram.bot_token = "previous-secret-value"
            config.telegram.proxy = "previous-public-value"
            save_channels_config(config, config_path)
            previous_public = config_path.read_bytes()
            previous_secrets = secret_path.read_bytes()

            config.telegram.bot_token = "replacement-secret-value"
            config.telegram.proxy = "replacement-public-value"
            real_replace = channel_config_module.os.replace

            def fail_public_replace(source, destination):
                if Path(destination) == config_path:
                    raise OSError("injected public replace failure")
                return real_replace(source, destination)

            with patch.object(
                channel_config_module.os,
                "replace",
                side_effect=fail_public_replace,
            ):
                with self.assertRaisesRegex(
                    ValueError,
                    "Channel config could not be written",
                ) as raised:
                    save_channels_config(config, config_path)

            message = str(raised.exception)
            self.assertNotIn("previous-secret-value", message)
            self.assertNotIn("replacement-secret-value", message)
            self.assertEqual(previous_public, config_path.read_bytes())
            self.assertEqual(previous_secrets, secret_path.read_bytes())

    def test_public_write_failure_removes_new_secret_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            secret_path = config_path.with_name("channel_secrets.json")
            config = load_channels_config(config_path)
            previous_public = config_path.read_bytes()
            config.telegram.bot_token = "new-secret-value"
            config.telegram.proxy = "new-public-value"
            real_replace = channel_config_module.os.replace

            def fail_public_replace(source, destination):
                if Path(destination) == config_path:
                    raise OSError("injected public replace failure")
                return real_replace(source, destination)

            with patch.object(
                channel_config_module.os,
                "replace",
                side_effect=fail_public_replace,
            ):
                with self.assertRaises(ValueError) as raised:
                    save_channels_config(config, config_path)

            self.assertNotIn("new-secret-value", str(raised.exception))
            self.assertEqual(previous_public, config_path.read_bytes())
            self.assertFalse(secret_path.exists())

    def test_concurrent_saves_keep_public_and_secret_snapshots_together(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            first_config = load_channels_config(config_path)
            second_config = load_channels_config(config_path)
            first_config.telegram.bot_token = "first-secret-value"
            first_config.telegram.proxy = "first-public-value"
            second_config.telegram.bot_token = "second-secret-value"
            second_config.telegram.proxy = "second-public-value"

            first_public_waiting = threading.Event()
            release_first_public = threading.Event()
            second_public_written = threading.Event()
            write_errors: list[Exception] = []
            errors_lock = threading.Lock()
            real_write = channel_config_module._write_json_atomically

            def controlled_write(path, payload):
                marker = payload["telegram"]["proxy"]
                if marker == "first-public-value":
                    first_public_waiting.set()
                    if not release_first_public.wait(timeout=5):
                        raise RuntimeError("timed out waiting to release first writer")
                real_write(path, payload)
                if marker == "second-public-value":
                    second_public_written.set()

            def save(config) -> None:
                try:
                    save_channels_config(config, config_path)
                except Exception as exc:
                    with errors_lock:
                        write_errors.append(exc)

            first_thread = threading.Thread(target=save, args=(first_config,))
            second_thread = threading.Thread(target=save, args=(second_config,))
            second_started = False

            with patch.object(
                channel_config_module,
                "_write_json_atomically",
                side_effect=controlled_write,
            ):
                first_thread.start()
                try:
                    self.assertTrue(first_public_waiting.wait(timeout=2))
                    second_thread.start()
                    second_started = True
                    self.assertFalse(second_public_written.wait(timeout=1))
                finally:
                    release_first_public.set()
                    first_thread.join(timeout=2)
                    if second_started:
                        second_thread.join(timeout=2)

            self.assertFalse(first_thread.is_alive())
            self.assertFalse(second_thread.is_alive())
            self.assertEqual([], write_errors)
            public_payload = json.loads(config_path.read_text(encoding="utf-8"))
            secret_payload = json.loads(
                config_path.with_name("channel_secrets.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(
                "second-public-value",
                public_payload["telegram"]["proxy"],
            )
            self.assertEqual("", public_payload["telegram"]["bot_token"])
            self.assertEqual(
                "second-secret-value",
                secret_payload["telegram.bot_token"],
            )

    def test_concurrent_reader_never_observes_mixed_channel_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "channels.json"
            initial = load_channels_config(config_path)
            initial.telegram.bot_token = "previous-secret-value"
            initial.telegram.proxy = "previous-public-value"
            save_channels_config(initial, config_path)

            replacement = load_channels_config(config_path)
            replacement.telegram.bot_token = "replacement-secret-value"
            replacement.telegram.proxy = "replacement-public-value"
            writer_waiting = threading.Event()
            release_writer = threading.Event()
            reader_done = threading.Event()
            reader_result: list[tuple[str, str]] = []
            real_write = channel_config_module._write_json_atomically

            def controlled_write(path, payload):
                writer_waiting.set()
                if not release_writer.wait(timeout=5):
                    raise RuntimeError("timed out waiting to release writer")
                real_write(path, payload)

            def read_config() -> None:
                loaded = load_channels_config(config_path)
                reader_result.append(
                    (loaded.telegram.proxy, loaded.telegram.bot_token),
                )
                reader_done.set()

            writer = threading.Thread(
                target=save_channels_config,
                args=(replacement, config_path),
            )
            reader = threading.Thread(target=read_config)
            with patch.object(
                channel_config_module,
                "_write_json_atomically",
                side_effect=controlled_write,
            ):
                writer.start()
                try:
                    self.assertTrue(writer_waiting.wait(timeout=2))
                    reader.start()
                    self.assertFalse(reader_done.wait(timeout=0.2))
                finally:
                    release_writer.set()
                    writer.join(timeout=2)
                    reader.join(timeout=2)

            self.assertFalse(writer.is_alive())
            self.assertFalse(reader.is_alive())
            self.assertEqual(
                [("replacement-public-value", "replacement-secret-value")],
                reader_result,
            )


class DeliveryStoreTests(unittest.TestCase):
    def test_delivery_store_persists_latest_target(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = DeliveryStore(Path(temp_dir) / "delivery.json")
            address = ChannelAddress(channel="telegram", chat_id="12345")

            store.remember(
                address.session_name,
                address,
                {"message_id": 9},
            )

            target = store.get_latest_target()
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(address.session_name, store.get_latest_session_name())
            self.assertEqual("telegram", target.address.channel)
            self.assertEqual("12345", target.address.chat_id)
            self.assertEqual(9, target.metadata["message_id"])


class RouteSessionStoreTests(unittest.TestCase):
    def test_store_persists_switch_and_rename(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "route_sessions.json"
            route_key = "telegram__12345__deadbeef"
            store = RouteSessionStore(path)

            first = store.get_current_session(route_key)
            second = store.create_session(route_key, title="Work")
            listed = store.list_sessions(route_key)

            self.assertEqual(second.session_name, listed[0].session_name)
            self.assertEqual(first.session_name, listed[1].session_name)

            switched = store.switch_session(route_key, 2)
            self.assertEqual(first.session_name, switched.session_name)

            renamed = store.rename_current_session(route_key, "Personal")
            self.assertEqual("Personal", renamed.title)

            reloaded = RouteSessionStore(path)
            current = reloaded.get_current_session(route_key)
            self.assertEqual(first.session_name, current.session_name)
            self.assertEqual("Personal", current.title)


def _gateway_scope(workspace: Path):
    context, session_store = build_test_runtime(workspace)
    core_session_service = SessionLifecycleService(
        context.session_store,
        context.agent_session_store,
        coordinator=context.coordinator,
    )
    session_service = GatewaySessionService(
        core_session_service,
        route_session_store=RouteSessionStore(workspace / "route_sessions.json"),
        delivery_store=DeliveryStore(workspace / "delivery.json"),
    )
    async def resolve_policy(_session_name: str) -> SessionExecutionPolicy:
        return SessionExecutionPolicy()

    async def resolve_turn_runtime(
        _session_name: str,
    ) -> ConversationTurnRuntime:
        return ConversationTurnRuntime(
            agent_provider=context.agent.provider,
            policy=SessionExecutionPolicy(),
        )

    return (
        SimpleNamespace(
            context=context,
            session_service=session_service,
            resolve_session_execution_policy=resolve_policy,
            resolve_scheduled_turn_runtime=resolve_turn_runtime,
        ),
        session_store,
    )


class GatewayRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_cleanup_failure_preserves_session_without_finalizing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            finalized: list[str] = []

            async def fail_cleanup(_session_name: str) -> None:
                raise RuntimeError("cleanup failed")

            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_cleanup=fail_cleanup,
                session_finalizer=finalized.append,
            )
            created = await service.create_session("cleanup-finalizer-protected")
            try:
                with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                    await service.delete_session(created.name)
                preserved = await service.load_session(created.name)
                remaining = await service.list_sessions()
                current_name = await service.get_current_session_name()
            finally:
                await context.coordinator.close()

            self.assertEqual(created.name, preserved.name)
            self.assertEqual([created.name], [item.name for item in remaining])
            self.assertEqual(created.name, current_name)
            self.assertEqual([], finalized)

    async def test_session_finalizer_runs_after_core_session_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            finalizer_observations: list[str] = []
            core_service = SessionLifecycleService(
                context.session_store,
                context.agent_session_store,
                coordinator=context.coordinator,
            )

            async def verify_finalizer(session_name: str) -> None:
                with self.assertRaises(ValueError):
                    await core_service.load_session(session_name)
                finalizer_observations.append(session_name)

            service = GatewaySessionService(
                core_service,
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_finalizer=verify_finalizer,
            )
            created = await service.create_session("finalizer-after-delete")
            try:
                deleted = await service.delete_session(created.name)
            finally:
                await context.coordinator.close()

            self.assertTrue(deleted)
            self.assertEqual([created.name], finalizer_observations)

    async def test_session_rename_updates_core_route_and_delivery_stores(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = RouteSessionStore(workspace / "route_sessions.json")
            delivery_store = DeliveryStore(workspace / "delivery.json")
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_store,
                delivery_store=delivery_store,
            )
            route_key = "telegram__12345__rename-success"
            original = route_store.get_current_session(route_key)
            delivery_store.remember(
                original.session_name,
                ChannelAddress(channel="telegram", chat_id="12345"),
            )
            await service.load_or_create_session(original.session_name)
            try:
                renamed = await service.rename_session(
                    original.session_name,
                    "renamed-session",
                )
                route_current = route_store.get_current_session(route_key)
                delivery_target = delivery_store.get_session_target(renamed.name)
                with self.assertRaises(ValueError):
                    await service.load_session(original.session_name)
            finally:
                await context.coordinator.close()

            self.assertEqual("renamed-session", renamed.name)
            self.assertEqual(renamed.name, route_current.session_name)
            self.assertIsNotNone(delivery_target)
            self.assertIsNone(
                delivery_store.get_session_target(original.session_name),
            )

    async def test_session_rename_rolls_back_when_route_store_rename_fails(self) -> None:
        class FailingRouteSessionStore(RouteSessionStore):
            fail_next_replace = False

            def replace_session_name(self, old_name: str, new_name: str) -> bool:
                changed = super().replace_session_name(old_name, new_name)
                if self.fail_next_replace:
                    self.fail_next_replace = False
                    raise OSError("route store write failed")
                return changed

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = FailingRouteSessionStore(workspace / "route_sessions.json")
            delivery_store = DeliveryStore(workspace / "delivery.json")
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_store,
                delivery_store=delivery_store,
            )
            route_key = "telegram__12345__rename-route-failure"
            original = route_store.get_current_session(route_key)
            delivery_store.remember(
                original.session_name,
                ChannelAddress(channel="telegram", chat_id="12345"),
            )
            await service.load_or_create_session(original.session_name)
            route_store.fail_next_replace = True
            try:
                with self.assertRaisesRegex(OSError, "route store write failed"):
                    await service.rename_session(
                        original.session_name,
                        "renamed-session",
                    )
                restored = await service.load_session(original.session_name)
                route_current = route_store.get_current_session(route_key)
            finally:
                await context.coordinator.close()

            self.assertEqual(original.session_name, restored.name)
            self.assertEqual(original.session_name, route_current.session_name)
            self.assertIsNotNone(
                delivery_store.get_session_target(original.session_name),
            )
            self.assertIsNone(
                delivery_store.get_session_target("renamed-session"),
            )

    async def test_session_rename_rolls_back_when_delivery_store_rename_fails(self) -> None:
        class FailingDeliveryStore(DeliveryStore):
            fail_next_replace = False

            def replace_session_name(self, old_name: str, new_name: str) -> bool:
                changed = super().replace_session_name(old_name, new_name)
                if self.fail_next_replace:
                    self.fail_next_replace = False
                    raise OSError("delivery store write failed")
                return changed

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = RouteSessionStore(workspace / "route_sessions.json")
            delivery_store = FailingDeliveryStore(workspace / "delivery.json")
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_store,
                delivery_store=delivery_store,
            )
            route_key = "telegram__12345__rename-delivery-failure"
            original = route_store.get_current_session(route_key)
            delivery_store.remember(
                original.session_name,
                ChannelAddress(channel="telegram", chat_id="12345"),
            )
            await service.load_or_create_session(original.session_name)
            delivery_store.fail_next_replace = True
            try:
                with self.assertRaisesRegex(OSError, "delivery store write failed"):
                    await service.rename_session(
                        original.session_name,
                        "renamed-session",
                    )
                restored = await service.load_session(original.session_name)
                route_current = route_store.get_current_session(route_key)
            finally:
                await context.coordinator.close()

            self.assertEqual(original.session_name, restored.name)
            self.assertEqual(original.session_name, route_current.session_name)
            self.assertIsNotNone(
                delivery_store.get_session_target(original.session_name),
            )
            self.assertIsNone(
                delivery_store.get_session_target("renamed-session"),
            )

    async def test_session_rename_reports_stable_error_when_rollback_fails(self) -> None:
        class UnrecoverableRouteSessionStore(RouteSessionStore):
            replace_calls = 0

            def replace_session_name(self, old_name: str, new_name: str) -> bool:
                self.replace_calls += 1
                changed = super().replace_session_name(old_name, new_name)
                if self.replace_calls == 1:
                    raise OSError("route store write failed")
                raise OSError("route rollback failed")

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = UnrecoverableRouteSessionStore(
                workspace / "route_sessions.json",
            )
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_store,
            )
            route_key = "telegram__12345__rename-incomplete-rollback"
            original = route_store.get_current_session(route_key)
            await service.load_or_create_session(original.session_name)
            try:
                with self.assertRaisesRegex(
                    RuntimeError,
                    "^Gateway Session rename failed and rollback was incomplete$",
                ) as captured:
                    await service.rename_session(
                        original.session_name,
                        "renamed-session",
                    )
                restored = await service.load_session(original.session_name)
            finally:
                await context.coordinator.close()

            self.assertIsInstance(captured.exception.__cause__, OSError)
            self.assertEqual(original.session_name, restored.name)

    async def test_route_session_delete_runs_session_policy_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            cleaned: list[str] = []
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                session_cleanup=cleaned.append,
            )
            route_key = "telegram__12345__policy"
            current = await service.current_route_session(route_key)
            await service.load_or_create_session(current.session_name)
            try:
                deleted = await service.delete_current_route_session(route_key)
            finally:
                await context.coordinator.close()

            self.assertEqual(current.session_name, deleted.deleted.session_name)
            self.assertEqual([current.session_name], cleaned)

    async def test_session_cleanup_failure_preserves_primary_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)

            async def fail_cleanup(_session_name: str) -> None:
                raise RuntimeError("cleanup failed")

            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                session_cleanup=fail_cleanup,
            )
            created = await service.create_session("cleanup-protected")
            try:
                with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                    await service.delete_session(created.name)
                preserved = await service.load_session(created.name)
            finally:
                await context.coordinator.close()

            self.assertEqual(created.name, preserved.name)

    async def test_bound_session_lookup_rejects_legacy_duplicate_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            session_service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(workspace / "route_sessions.json"),
            )
            for name in ("stage-one", "stage-two"):
                session = session_store.create_session(name)
                session.metadata["channel_type"] = "telegram"
                session.metadata["channel_integration_id"] = "telegram"
                session_store.save_session(session)

            try:
                with self.assertRaisesRegex(ValueError, "multiple Sessions"):
                    await session_service.bound_session_for_channel(
                        channel_type="telegram",
                        channel_integration_id="telegram",
                    )
            finally:
                await context.coordinator.close()

    async def test_inbound_user_id_routes_to_user_scoped_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, parent_session_store = build_test_runtime(workspace / "parent")
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            beta_scope, beta_session_store = _gateway_scope(workspace / "beta")
            bus = MessageBus()

            async def runtime_for_user(user_id: str):
                return {
                    "alpha@example.test": alpha_scope,
                    "beta@example.test": beta_scope,
                }[user_id]

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )

            try:
                await gateway.handle_inbound_message(
                    make_inbound(
                        "hello alpha",
                        message_id=1,
                        chat_id="shared-chat",
                        user_id="alpha@example.test",
                    ),
                )
                alpha_outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )

                await gateway.handle_inbound_message(
                    make_inbound(
                        "hello beta",
                        message_id=2,
                        chat_id="shared-chat",
                        user_id="beta@example.test",
                    ),
                )
                beta_outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()
                await beta_scope.context.coordinator.close()

            self.assertEqual("pong", alpha_outbound.text)
            self.assertEqual("pong", beta_outbound.text)
            self.assertEqual([], parent_session_store.list_sessions())
            self.assertEqual(1, len(alpha_session_store.list_sessions()))
            self.assertEqual(1, len(beta_session_store.list_sessions()))
            self.assertEqual(
                alpha_session_store.list_sessions()[0].name,
                alpha_session_store.get_current_session_name(),
            )
            self.assertEqual(
                beta_session_store.list_sessions()[0].name,
                beta_session_store.get_current_session_name(),
            )

    async def test_untrusted_requested_session_stays_in_user_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, parent_session_store = build_test_runtime(
                workspace / "parent"
            )
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            bus = MessageBus()

            async def runtime_for_user(_user_id: str):
                return alpha_scope

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )
            inbound = make_inbound(
                "hello alpha",
                chat_id="shared-chat",
                user_id="alpha@example.test",
            )
            inbound.metadata["session_name"] = "requested-session"

            try:
                await gateway.handle_inbound_message(inbound)
                outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()

            self.assertEqual("pong", outbound.text)
            self.assertEqual([], parent_session_store.list_sessions())
            self.assertEqual(
                "requested-session",
                alpha_session_store.get_current_session_name(),
            )

    async def test_trusted_requested_session_can_use_shared_scope(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, parent_session_store = build_test_runtime(
                workspace / "parent"
            )
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            bus = MessageBus()

            async def runtime_for_user(_user_id: str):
                return alpha_scope

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )
            inbound = make_inbound(
                "hello shared",
                chat_id="shared-chat",
                user_id="alpha@example.test",
            )
            inbound.metadata = trusted_shared_session_metadata(
                "trusted-shared",
                metadata=inbound.metadata,
            )

            try:
                await gateway.handle_inbound_message(inbound)
                outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()

            self.assertEqual("pong", outbound.text)
            self.assertEqual([], alpha_session_store.list_sessions())
            self.assertEqual(
                "trusted-shared",
                parent_session_store.get_current_session_name(),
            )

    async def test_inbound_user_id_with_bound_channel_uses_shared_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, parent_session_store = build_test_runtime(workspace / "parent")
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            bus = MessageBus()
            bound = parent_session_store.create_session("event-stage")
            bound.metadata["channel_type"] = "discord"
            bound.metadata["channel_integration_id"] = "discord"
            parent_session_store.save_session(bound)

            async def runtime_for_user(_user_id: str):
                return alpha_scope

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )

            try:
                await gateway.handle_inbound_message(
                    make_inbound(
                        "hello stage",
                        channel="discord",
                        chat_id="shared-chat",
                        user_id="alpha@example.test",
                    ),
                )
                outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()

            self.assertEqual("pong", outbound.text)
            self.assertEqual([], list(alpha_session_store.base_dir.glob("*.jsonl")))
            self.assertEqual(2, len(parent_session_store.load_session("event-stage").history))

    async def test_inbound_user_id_with_channel_default_session_uses_private_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, parent_session_store = build_test_runtime(workspace / "parent")
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            bus = MessageBus()

            async def runtime_for_user(_user_id: str):
                return alpha_scope

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )
            inbound = make_inbound(
                "hello stage",
                channel="discord",
                chat_id="shared-chat",
                user_id="alpha@example.test",
            )
            inbound.metadata["channel_default_session_name"] = "event-stage"

            try:
                await gateway.handle_inbound_message(inbound)
                outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()

            self.assertEqual("pong", outbound.text)
            self.assertEqual([], list(parent_session_store.base_dir.glob("*.jsonl")))
            self.assertEqual(1, len(alpha_session_store.list_sessions()))
            alpha_session = alpha_session_store.get_current_session_name()
            assert alpha_session is not None
            self.assertEqual(2, len(alpha_session_store.load_session(alpha_session).history))

    async def test_inbound_user_ids_with_channel_default_session_do_not_share_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            parent_context, _parent_session_store = build_test_runtime(workspace / "parent")
            alpha_scope, alpha_session_store = _gateway_scope(workspace / "alpha")
            beta_scope, beta_session_store = _gateway_scope(workspace / "beta")
            bus = MessageBus()

            async def runtime_for_user(user_id: str):
                return {
                    "alpha@example.test": alpha_scope,
                    "beta@example.test": beta_scope,
                }[user_id]

            gateway = build_test_gateway(
                parent_context,
                bus,
                runtime_for_user=runtime_for_user,
            )
            alpha_session_a: str | None = None
            alpha_session_b: str | None = None
            outbound_alpha = make_inbound(
                "hello alpha",
                message_id=1,
                chat_id="shared-chat",
                user_id="alpha@example.test",
            )
            outbound_alpha.metadata["channel_default_session_name"] = "event-stage"
            outbound_beta = make_inbound(
                "hello beta",
                message_id=2,
                chat_id="shared-chat",
                user_id="beta@example.test",
            )
            outbound_beta.metadata["channel_default_session_name"] = "event-stage"

            try:
                await gateway.handle_inbound_message(outbound_alpha)
                alpha_outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )

                await gateway.handle_inbound_message(outbound_beta)
                beta_outbound = await asyncio.wait_for(
                    bus.consume_outbound(),
                    timeout=0.2,
                )

                alpha_session_a = alpha_session_store.get_current_session_name()
                alpha_session_b = beta_session_store.get_current_session_name()
            finally:
                await parent_context.coordinator.close()
                await alpha_scope.context.coordinator.close()
                await beta_scope.context.coordinator.close()

            self.assertEqual("pong", alpha_outbound.text)
            self.assertEqual("pong", beta_outbound.text)
            self.assertIsNotNone(alpha_session_a)
            self.assertIsNotNone(alpha_session_b)
            self.assertNotEqual(alpha_session_a, alpha_session_b)
            self.assertEqual(1, len(alpha_session_store.list_sessions()))
            self.assertEqual(1, len(beta_session_store.list_sessions()))
            self.assertEqual(2, len(alpha_session_store.load_session(alpha_session_a).history))
            self.assertEqual(2, len(beta_session_store.load_session(alpha_session_b).history))

    async def test_handle_inbound_message_routes_response_and_remembers_delivery(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            inbound = make_inbound("ping", message_id=7)

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            self.assertEqual("telegram", outbound.address.channel)
            self.assertEqual("12345", outbound.address.chat_id)
            self.assertEqual(7, outbound.metadata["message_id"])

            current = route_session_store.get_current_session(inbound.route_key)
            self.assertNotEqual(inbound.session_name, current.session_name)

            target = delivery_store.get_session_target(current.session_name)
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(7, target.metadata["message_id"])
            self.assertIsNone(delivery_store.get_session_target(inbound.session_name))

    async def test_handle_inbound_message_publishes_stage_event_before_reply(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            captured_events: list[tuple[str, OutboundMessage]] = []

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            gateway = build_test_gateway(
                context,
                bus,
                stage_event_publisher=publish_stage_event,
            )
            inbound = make_inbound("ping", message_id=7)

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            self.assertEqual(1, len(captured_events))
            stage_session_name, stage_outbound = captured_events[0]
            self.assertNotEqual(inbound.session_name, stage_session_name)
            self.assertEqual("pong", stage_outbound.text)
            self.assertEqual("telegram", stage_outbound.address.channel)

    async def test_inbound_channel_uses_bound_session_before_route_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            session_service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_session_store,
                delivery_store=delivery_store,
            )
            bound = session_store.create_session("event-stage")
            bound.metadata["channel_type"] = "telegram"
            bound.metadata["channel_integration_id"] = "telegram"
            session_store.save_session(bound)
            captured_events: list[tuple[str, OutboundMessage]] = []

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            gateway = build_test_gateway(
                context,
                bus,
                session_service=session_service,
                stage_event_publisher=publish_stage_event,
            )

            await gateway.handle_inbound_message(make_inbound("ping", message_id=7))
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            self.assertEqual("event-stage", captured_events[0][0])
            self.assertEqual("event-stage", session_store.load_session("event-stage").name)
            self.assertFalse(route_session_store.path.exists())

    async def test_inbound_message_with_requested_session_creates_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            session_service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=route_session_store,
                delivery_store=delivery_store,
            )
            captured_events: list[tuple[str, OutboundMessage]] = []
            context_changes: list[tuple[str, str]] = []

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            async def notify_context_change(
                session_name: str,
                reason: str,
            ) -> None:
                context_changes.append((session_name, reason))

            gateway = build_test_gateway(
                context,
                bus,
                session_service=session_service,
                stage_event_publisher=publish_stage_event,
                runtime_context_change_notifier=notify_context_change,
            )
            inbound = make_inbound("ping", message_id=17, user_id="u1")
            inbound.metadata["session_name"] = "front-stage"

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            self.assertEqual("front-stage", captured_events[0][0])
            stored_session = session_store.load_session("front-stage")
            self.assertEqual("front-stage", stored_session.name)
            self.assertEqual("chat_only", stored_session.metadata["route_mode"])
            self.assertEqual(
                [("front-stage", "gateway_session_initialized")],
                context_changes,
            )
            self.assertFalse(route_session_store.path.exists())
            target = delivery_store.get_session_target("front-stage")
            self.assertIsNotNone(target)
            assert target is not None
            self.assertEqual(17, target.metadata["message_id"])

    async def test_gateway_timeout_publishes_failure_instead_of_dropping_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            captured_events: list[tuple[str, OutboundMessage]] = []

            async def fail_turn(*args, **kwargs):
                del args, kwargs
                raise TimeoutError("timed out")

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            context.coordinator.handle_user_turn = fail_turn  # type: ignore[method-assign]
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
                stage_event_publisher=publish_stage_event,
            )

            await gateway.handle_inbound_message(make_inbound("ping", message_id=19))
            outbound = await bus.consume_outbound()

            self.assertEqual("Request failed: timed out", outbound.text)
            self.assertEqual(1, len(captured_events))
            self.assertEqual("Request failed: timed out", captured_events[0][1].text)

    async def test_handle_inbound_message_supports_image_only_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            inbound = make_inbound(
                "",
                message_id=17,
                image_urls=[
                    {
                        "attachment_id": "img_demo",
                        "url": "attachment://img_demo",
                        "preview_url": "/api/attachments/img_demo/content",
                    }
                ],
            )

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            current = route_session_store.get_current_session(inbound.route_key)
            session = session_store.load_session(current.session_name)
            self.assertIsInstance(session.history[0].content, list)
            self.assertEqual(
                "attachment://img_demo",
                session.history[0].content[0]["image_url"]["url"],
            )

    async def test_handle_inbound_message_ignores_images_when_vision_is_disabled(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            context.supports_image_input = False
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            inbound = make_inbound(
                "",
                message_id=19,
                image_urls=[
                    {
                        "attachment_id": "img_demo",
                        "url": "attachment://img_demo",
                        "preview_url": "/api/attachments/img_demo/content",
                    }
                ],
            )

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            current = route_session_store.get_current_session(inbound.route_key)
            session = session_store.load_session(current.session_name)
            self.assertEqual("", session.history[0].content)

    async def test_handle_inbound_message_supports_file_only_payloads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            file_attachment = context.attachment_store.create_file_attachment(
                b"hello from uploaded gateway file\n",
                content_type="text/plain",
                filename="notes.txt",
            )
            inbound = make_inbound(
                "",
                message_id=18,
                files=[{"attachment_id": file_attachment.attachment_id}],
            )

            await gateway.handle_inbound_message(inbound)
            outbound = await bus.consume_outbound()

            self.assertEqual("pong", outbound.text)
            current = route_session_store.get_current_session(inbound.route_key)
            session = session_store.load_session(current.session_name)
            visible_content = session.history[0].content

            self.assertIsInstance(visible_content, list)
            assert isinstance(visible_content, list)
            self.assertEqual("file_attachment", visible_content[0]["type"])
            self.assertEqual(
                "notes.txt",
                visible_content[0]["file_attachment"]["name"],
            )
            self.assertEqual(
                file_attachment.attachment_id,
                visible_content[0]["file_attachment"]["attachment_id"],
            )

    async def test_file_attachments_do_not_override_chat_only_route_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            context.tool_registry_factory = (
                lambda *_args: SimpleNamespace(names=lambda: ["read_text_file"])
            )
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            file_attachment = context.attachment_store.create_file_attachment(
                b"hello from uploaded gateway file\n",
                content_type="text/plain",
                filename="notes.txt",
            )

            await gateway.handle_inbound_message(
                make_inbound("/route chat", message_id=41),
            )
            switched = await bus.consume_outbound()

            await gateway.handle_inbound_message(
                make_inbound(
                    "Please set a cron reminder",
                    message_id=42,
                    files=[{"attachment_id": file_attachment.attachment_id}],
                )
            )
            outbound = await bus.consume_outbound()

            self.assertEqual("Switched route mode to: chat_only", switched.text)
            self.assertEqual("pong", outbound.text)
            self.assertNotIn("async_result", outbound.metadata)

            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

    async def test_handle_inbound_message_uses_structured_response_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            session = context.session_store.load_or_create_session("structured")

            async def fake_handle_user_turn(*args, **kwargs):
                del args, kwargs
                return SimpleNamespace(
                    session=session,
                    response_text="report.txt",
                    response_content=[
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
                        }
                    ],
                    delegated=False,
                    completed=True,
                )

            context.coordinator.handle_user_turn = fake_handle_user_turn  # type: ignore[method-assign]

            await gateway.handle_inbound_message(make_inbound("send file", message_id=32))
            outbound = await bus.consume_outbound()

            self.assertIn("report.txt", outbound.text)
            self.assertIsInstance(outbound.content, list)
            assert isinstance(outbound.content, list)
            self.assertEqual("file_attachment", outbound.content[0]["type"])
            self.assertEqual(
                "report.txt",
                outbound.content[0]["file_attachment"]["name"],
            )

    async def test_role_commands_are_read_only_in_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )

            await gateway.handle_inbound_message(
                make_inbound("/role current", message_id=21),
            )
            current = await bus.consume_outbound()

            await gateway.handle_inbound_message(
                make_inbound("/role list", message_id=22),
            )
            listed = await bus.consume_outbound()

            await gateway.handle_inbound_message(
                make_inbound("/role set default", message_id=23),
            )
            switched = await bus.consume_outbound()

            self.assertEqual("Current role: default", current.text)
            self.assertIn("Available roles:", listed.text)
            self.assertIn("* default", listed.text)
            self.assertEqual(
                "Admin access is required; use EchoBot Admin or Console.",
                switched.text,
            )

    async def test_gateway_smoke_command_replies_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            captured_events: list[tuple[str, OutboundMessage]] = []

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                route_session_store=RouteSessionStore(workspace / "route_sessions.json"),
                stage_event_publisher=publish_stage_event,
            )

            await gateway.handle_inbound_message(
                make_inbound("/ping DISCORD_OK", message_id=2401),
            )
            outbound = await bus.consume_outbound()

            self.assertEqual("DISCORD_OK", outbound.text)
            self.assertEqual("DISCORD_OK", captured_events[0][1].text)

    async def test_runtime_command_is_read_only_in_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )

            await gateway.handle_inbound_message(
                make_inbound("/runtime get delegated_ack_enabled", message_id=24),
            )
            current = await bus.consume_outbound()
            self.assertEqual(
                "delegated_ack_enabled = on",
                current.text,
            )

            await gateway.handle_inbound_message(
                make_inbound("/runtime set delegated_ack_enabled off", message_id=25),
            )
            disabled = await bus.consume_outbound()
            self.assertEqual(
                "Admin access is required; use EchoBot Admin or Console.",
                disabled.text,
            )
            self.assertTrue(context.coordinator.delegated_ack_enabled)

            settings_path = workspace / ".echobot" / "runtime_settings.json"
            self.assertFalse(settings_path.exists())

            inbound = make_inbound("Please set a cron reminder", message_id=26)
            await gateway.handle_inbound_message(inbound)

            outbound = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)
            self.assertEqual("pong", outbound.text)
            self.assertNotIn("async_result", outbound.metadata)

            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

            current_session = route_session_store.get_current_session(inbound.route_key)
            session = session_store.load_session(current_session.session_name)
            history_contents = [message.content for message in session.history]
            self.assertNotIn("working", history_contents)
            self.assertNotIn("done", history_contents)
            self.assertIn("pong", history_contents)

    async def test_gateway_route_mode_can_only_restrict_route_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            context_changes: list[tuple[str, str]] = []

            async def notify_context_change(
                session_name: str,
                reason: str,
            ) -> None:
                context_changes.append((session_name, reason))

            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
                runtime_context_change_notifier=notify_context_change,
            )
            route_key = make_inbound("ping").route_key

            await gateway.handle_inbound_message(
                make_inbound("/route current", message_id=27),
            )
            current = await bus.consume_outbound()
            self.assertEqual("Current route mode: auto", current.text)

            await gateway.handle_inbound_message(
                make_inbound("/route chat", message_id=28),
            )
            switched_to_chat = await bus.consume_outbound()
            self.assertEqual(
                "Switched route mode to: chat_only",
                switched_to_chat.text,
            )

            current_route_session = route_session_store.get_current_session(route_key)
            session = session_store.load_session(current_route_session.session_name)
            self.assertEqual("chat_only", session.metadata["route_mode"])
            self.assertEqual(
                [(current_route_session.session_name, "gateway_route_mode_changed")],
                context_changes,
            )

            await gateway.handle_inbound_message(
                make_inbound("Please set a cron reminder", message_id=29),
            )
            chat_reply = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)
            self.assertEqual("pong", chat_reply.text)
            self.assertNotIn("async_result", chat_reply.metadata)

            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

            await gateway.handle_inbound_message(
                make_inbound("/route agent", message_id=30),
            )
            switched_to_agent = await bus.consume_outbound()
            self.assertEqual(
                "Admin access is required; use EchoBot Admin or Console.",
                switched_to_agent.text,
            )
            session = session_store.load_session(current_route_session.session_name)
            self.assertEqual("chat_only", session.metadata["route_mode"])
            self.assertEqual(1, len(context_changes))

            await gateway.handle_inbound_message(
                make_inbound("How are you today?", message_id=31),
            )
            first = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)
            self.assertEqual("pong", first.text)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

    async def test_gateway_configuration_mutations_require_admin(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                route_session_store=route_session_store,
            )

            await gateway.handle_inbound_message(
                make_inbound("/role set default", message_id=301),
            )
            role_result = await bus.consume_outbound()
            await gateway.handle_inbound_message(
                make_inbound(
                    "/runtime set delegated_ack_enabled off",
                    message_id=302,
                ),
            )
            runtime_result = await bus.consume_outbound()
            await gateway.handle_inbound_message(
                make_inbound("/route agent", message_id=303),
            )
            route_result = await bus.consume_outbound()

            denial = "Admin access is required; use EchoBot Admin or Console."
            self.assertEqual(denial, role_result.text)
            self.assertEqual(denial, runtime_result.text)
            self.assertEqual(denial, route_result.text)
            self.assertTrue(context.coordinator.delegated_ack_enabled)
            self.assertFalse((workspace / ".echobot" / "runtime_settings.json").exists())
            self.assertEqual([], list(session_store.base_dir.glob("*.jsonl")))

    async def test_private_route_session_ignores_legacy_force_agent_metadata(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                route_session_store=route_session_store,
            )
            inbound = make_inbound("Please set a cron reminder", message_id=304)
            route_session = route_session_store.get_current_session(
                inbound.route_key,
            )
            session = session_store.load_or_create_session(route_session.session_name)
            session.metadata["route_mode"] = "force_agent"
            session_store.save_session(session)

            await gateway.handle_inbound_message(inbound)
            outbound = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)

            self.assertEqual("pong", outbound.text)
            self.assertNotIn("async_result", outbound.metadata)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

    async def test_agent_style_message_returns_immediate_and_final_reply(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            bound = session_store.create_session("admin-agent")
            bound.metadata.update(
                {
                    "channel_type": "telegram",
                    "channel_integration_id": "telegram",
                    "route_mode": "auto",
                }
            )
            session_store.save_session(bound)

            await gateway.handle_inbound_message(
                make_inbound("Please set a cron reminder", message_id=8),
            )

            first = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)
            second = await asyncio.wait_for(bus.consume_outbound(), timeout=5)  # Allow the background job to finish.

            self.assertEqual("working", first.text)
            self.assertEqual("done", second.text)
            self.assertTrue(second.metadata["async_result"])
            self.assertEqual("completed", second.metadata["job_status"])

    async def test_agent_style_message_can_disable_immediate_ack(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(
                workspace,
                delegated_ack_enabled=False,
            )
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            bound = session_store.create_session("admin-agent")
            bound.metadata.update(
                {
                    "channel_type": "telegram",
                    "channel_integration_id": "telegram",
                    "route_mode": "auto",
                }
            )
            session_store.save_session(bound)

            inbound = make_inbound("Please set a cron reminder", message_id=8)
            await gateway.handle_inbound_message(inbound)

            outbound = await asyncio.wait_for(bus.consume_outbound(), timeout=5)  # Allow the background job to finish.
            self.assertEqual("done", outbound.text)
            self.assertTrue(outbound.metadata["async_result"])
            self.assertEqual("completed", outbound.metadata["job_status"])

            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(bus.consume_outbound(), timeout=0.05)

            session = session_store.load_session("admin-agent")
            history_contents = [message.content for message in session.history]
            self.assertNotIn("working", history_contents)
            self.assertIn("done", history_contents)

    async def test_deleting_current_route_session_cancels_background_job(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )

            inbound = make_inbound("Please set a cron reminder", message_id=8)
            current = await gateway._session_service.current_route_session(
                inbound.route_key,
            )
            execution = await context.coordinator.handle_user_turn(
                current.session_name,
                inbound.text,
                route_mode="force_agent",
            )
            self.assertTrue(execution.delegated)
            self.assertFalse(execution.completed)
            visible_path = session_store.base_dir / f"{current.session_name}.jsonl"
            agent_path = (
                context.agent_session_store.base_dir / f"{current.session_name}.jsonl"
            )
            self.assertTrue(visible_path.exists())

            await gateway.handle_inbound_message(
                make_inbound("/delete", message_id=9),
            )
            deleted = await asyncio.wait_for(bus.consume_outbound(), timeout=0.2)
            replacement = route_session_store.get_current_session(inbound.route_key)

            self.assertIn("fresh one", deleted.text)
            self.assertEqual(
                replacement.session_name,
                deleted.delivery_policy[EGRESS_SESSION_METADATA_KEY],
            )
            self.assertFalse(visible_path.exists())
            self.assertFalse(agent_path.exists())

            await asyncio.sleep(1.3)

            self.assertFalse(visible_path.exists())
            self.assertFalse(agent_path.exists())
            self.assertNotEqual(current.session_name, replacement.session_name)

    async def test_same_route_messages_are_serialized(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )

            active = 0
            max_active = 0

            async def slow_handle(_message) -> None:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                await asyncio.sleep(0.05)
                active -= 1

            gateway._handle_inbound_message = slow_handle  # type: ignore[method-assign]

            await asyncio.gather(
                gateway.handle_inbound_message(make_inbound("first", message_id=1)),
                gateway.handle_inbound_message(make_inbound("second", message_id=2)),
            )

            self.assertEqual(1, max_active)

    async def test_scheduling_result_uses_schedule_specific_roleplay_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            session_store = SessionStore(workspace / "sessions")
            role_registry = RoleCardRegistry.discover(project_root=workspace)
            coordinator = ConversationCoordinator(
                session_store=session_store,
                agent_runner=FakeCronSetupRunner(),
                decision_engine=DecisionEngine(),
                roleplay_engine=RoleplayEngine(AgentCore(FakeProvider()), role_registry),
                role_registry=role_registry,
            )

            result = await coordinator.handle_user_turn(
                "demo",
                "Please set a cron reminder",
            )
            await asyncio.sleep(0.05)
            session = session_store.load_session("demo")
            await coordinator.close()

            self.assertEqual("working", result.response_text)
            self.assertEqual("scheduled-visible", session.history[-1].content)

    async def test_cron_text_job_roleplays_visible_notification_and_keeps_raw_content(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            delivery_store.remember(
                "demo",
                ChannelAddress(channel="telegram", chat_id="12345"),
                {"message_id": 11},
            )
            job = CronJob(
                id="job_due",
                name="Meeting reminder",
                schedule=CronSchedule(kind="at", at="2030-01-01T09:00:00+08:00"),
                payload=CronPayload(
                    kind="text",
                    content="该去开会了！",
                    session_name="demo",
                ),
            )

            content = await gateway._build_cron_job_executor()(job)
            visible_session = session_store.load_session("demo")
            raw_session = context.agent_session_store.load_session("demo")
            outbound = await bus.consume_outbound()

            self.assertEqual("due-visible", content)
            self.assertEqual("due-visible", visible_session.history[-1].content)
            self.assertEqual("该去开会了！", raw_session.history[-1].content)
            self.assertEqual("due-visible", outbound.text)
            self.assertTrue(outbound.metadata["scheduled"])
            self.assertEqual("cron", outbound.metadata["schedule_kind"])

    async def test_async_job_completion_publishes_stage_event_before_reply(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            captured_events: list[tuple[str, OutboundMessage]] = []

            async def publish_stage_event(
                session_name: str,
                outbound: OutboundMessage,
            ) -> None:
                captured_events.append((session_name, outbound))

            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
                stage_event_publisher=publish_stage_event,
            )
            delivery_store.remember(
                "demo",
                ChannelAddress(channel="telegram", chat_id="12345"),
                {"message_id": 11},
            )

            await gateway._publish_session_response("demo", "async done")
            outbound = await bus.consume_outbound()

            self.assertEqual("async done", outbound.text)
            self.assertEqual(1, len(captured_events))
            self.assertEqual("demo", captured_events[0][0])
            self.assertEqual("async done", captured_events[0][1].text)

    async def test_session_commands_create_switch_rename_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            bus = MessageBus()
            delivery_store = DeliveryStore(workspace / "delivery.json")
            route_session_store = RouteSessionStore(workspace / "route_sessions.json")
            gateway = build_test_gateway(
                context,
                bus,
                delivery_store=delivery_store,
                route_session_store=route_session_store,
            )
            route_key = make_inbound("ping").route_key

            await gateway.handle_inbound_message(make_inbound("ping", message_id=1))
            await bus.consume_outbound()
            first = route_session_store.get_current_session(route_key)
            first_session_path = session_store.base_dir / f"{first.session_name}.jsonl"
            self.assertTrue(first_session_path.exists())

            await gateway.handle_inbound_message(
                make_inbound("/new Work", message_id=2),
            )
            outbound = await bus.consume_outbound()
            self.assertIn("Work", outbound.text)
            second = route_session_store.get_current_session(route_key)
            self.assertNotEqual(first.session_name, second.session_name)

            await gateway.handle_inbound_message(make_inbound("ping again", message_id=3))
            await bus.consume_outbound()
            second_session_path = session_store.base_dir / f"{second.session_name}.jsonl"
            self.assertTrue(second_session_path.exists())

            await gateway.handle_inbound_message(make_inbound("/ls", message_id=4))
            outbound = await bus.consume_outbound()
            self.assertIn("Sessions for this chat:", outbound.text)
            self.assertIn("Work", outbound.text)

            await gateway.handle_inbound_message(
                make_inbound("/session switch 2", message_id=5),
            )
            outbound = await bus.consume_outbound()
            self.assertIn(first.short_id, outbound.text)
            switched = route_session_store.get_current_session(route_key)
            self.assertEqual(first.session_name, switched.session_name)

            await gateway.handle_inbound_message(
                make_inbound("/rename Personal", message_id=6),
            )
            outbound = await bus.consume_outbound()
            self.assertIn("Personal", outbound.text)
            renamed = route_session_store.get_current_session(route_key)
            self.assertEqual("Personal", renamed.title)

            await gateway.handle_inbound_message(make_inbound("/delete", message_id=7))
            outbound = await bus.consume_outbound()
            self.assertIn("Now using", outbound.text)

            current = route_session_store.get_current_session(route_key)
            self.assertEqual(second.session_name, current.session_name)
            self.assertFalse(first_session_path.exists())
            self.assertIsNone(delivery_store.get_session_target(first.session_name))
            self.assertIsNotNone(delivery_store.get_session_target(second.session_name))


class GatewaySessionBindingLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_delete_waits_for_shared_binding_lock(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            binding_lock = AsyncReentrantLock()
            gateway = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_binding_lock=binding_lock,
            )
            try:
                created = await gateway.create_session("demo")
                lock_held = asyncio.Event()
                release_lock = asyncio.Event()

                async def hold_binding_lock() -> None:
                    async with binding_lock:
                        lock_held.set()
                        await release_lock.wait()

                holder = asyncio.create_task(hold_binding_lock())
                await lock_held.wait()
                delete_task = asyncio.create_task(gateway.delete_session(created.name))
                await asyncio.sleep(0)
                self.assertFalse(delete_task.done())
                release_lock.set()
                await holder
                self.assertTrue(await delete_task)

                recreated = await gateway.create_session("reentrant")
                async with binding_lock:
                    renamed = await gateway.rename_session(
                        recreated.name,
                        "reentered",
                    )
            finally:
                await context.coordinator.close()

            self.assertEqual("reentered", renamed.name)

    async def test_gateway_rename_waits_for_role_delete_binding_transaction(
        self,
    ) -> None:
        class BlockingRoleService(RoleService):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.snapshot_complete = asyncio.Event()
                self.allow_delete_to_continue = asyncio.Event()

            async def _session_names_using_role(self, role_name: str) -> list[str]:
                session_names = await super()._session_names_using_role(role_name)
                self.snapshot_complete.set()
                await self.allow_delete_to_continue.wait()
                return session_names

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            binding_lock = AsyncReentrantLock()
            gateway = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_binding_lock=binding_lock,
            )
            roles = BlockingRoleService(
                context.role_registry,
                gateway,
                binding_lock=binding_lock,
            )
            try:
                await roles.create_role("Host", "Host prompt")
                created = await gateway.create_session("demo")
                await gateway.update_session_metadata(
                    created.name,
                    lambda metadata: set_role_name(metadata, "host"),
                )

                delete_task = asyncio.create_task(roles.delete_role("host"))
                await roles.snapshot_complete.wait()
                rename_task = asyncio.create_task(
                    gateway.rename_session(created.name, "renamed"),
                )
                await asyncio.sleep(0)
                self.assertFalse(rename_task.done())

                roles.allow_delete_to_continue.set()
                deleted, renamed = await asyncio.gather(delete_task, rename_task)
            finally:
                await context.coordinator.close()

            self.assertEqual("host", deleted)
            self.assertEqual("renamed", renamed.name)
            self.assertIsNone(context.role_registry.get("host"))
            final_session = await gateway.load_session("renamed")
            self.assertEqual(
                "default",
                role_name_from_metadata(final_session.metadata),
            )


class GatewaySessionDeletionJournalTests(unittest.IsolatedAsyncioTestCase):
    def _service(
        self,
        context: RuntimeContext,
        workspace: Path,
        *,
        route_store: RouteSessionStore | None = None,
        delivery_store: DeliveryStore | None = None,
        finalizer=None,
    ) -> GatewaySessionService:
        return GatewaySessionService(
            SessionLifecycleService(
                context.session_store,
                context.agent_session_store,
                coordinator=context.coordinator,
            ),
            route_session_store=route_store
            or RouteSessionStore(workspace / "route_sessions.json"),
            delivery_store=delivery_store
            or DeliveryStore(workspace / "delivery.json"),
            session_finalizer=finalizer,
        )

    async def test_journal_rejects_out_of_order_stage_before_persisting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "session_deletions.json"
            journal = SessionDeletionJournal(path)
            journal.begin("demo")

            with self.assertRaisesRegex(
                SessionDeletionJournalError,
                "journal is invalid",
            ):
                journal.mark_stage("demo", "delivery_cleaned")

            current = journal.get("demo")
            self.assertIsNotNone(current)
            assert current is not None
            self.assertFalse(current.delivery_cleaned)
            reloaded = SessionDeletionJournal(path).get("demo")
            self.assertEqual(current, reloaded)

    async def test_finalizer_failure_blocks_recreation_until_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            calls = 0

            async def fail_once(_session_name: str) -> None:
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise OSError("finalizer write failed")

            service = self._service(context, workspace, finalizer=fail_once)
            created = await service.create_session("finalizer-pending")
            try:
                with self.assertRaisesRegex(OSError, "finalizer write failed"):
                    await service.delete_session(created.name)
                with self.assertRaises(SessionDeletionPendingError):
                    await service.load_or_create_session(created.name)
                with self.assertRaises(SessionDeletionPendingError):
                    await service.create_session(created.name)
                with self.assertRaises(SessionDeletionPendingError):
                    await service.rename_session("default", created.name)

                self.assertTrue(await service.delete_session(created.name))
                recreated = await service.create_session(created.name)
            finally:
                await context.coordinator.close()

            self.assertEqual(created.name, recreated.name)
            self.assertEqual(2, calls)

    async def test_route_cleanup_failure_reconciles_after_restart(self) -> None:
        class FailOnceRouteSessionStore(RouteSessionStore):
            def __init__(self, path: Path) -> None:
                super().__init__(path)
                self.fail_next_remove = True

            def remove_session(self, session_name: str) -> bool:
                if self.fail_next_remove:
                    self.fail_next_remove = False
                    raise OSError("route removal failed")
                return super().remove_session(session_name)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_key = "telegram__route-cleanup-failure"
            route_store = FailOnceRouteSessionStore(workspace / "route_sessions.json")
            delivery_store = DeliveryStore(workspace / "delivery.json")
            service = self._service(
                context,
                workspace,
                route_store=route_store,
                delivery_store=delivery_store,
            )
            route = route_store.get_current_session(route_key)
            await service.load_or_create_session(route.session_name)
            delivery_store.remember(
                route.session_name,
                ChannelAddress(channel="telegram", chat_id="42"),
            )
            try:
                with self.assertRaisesRegex(OSError, "route removal failed"):
                    await service.delete_session(route.session_name)
                with self.assertRaises(SessionDeletionPendingError):
                    await service.load_or_create_session(route.session_name)

                restarted = self._service(
                    context,
                    workspace,
                    route_store=RouteSessionStore(workspace / "route_sessions.json"),
                    delivery_store=DeliveryStore(workspace / "delivery.json"),
                )
                await restarted.reconcile_pending_deletions()
                replacement = await restarted.current_route_session(route_key)
            finally:
                await context.coordinator.close()

            self.assertNotEqual(route.session_name, replacement.session_name)
            self.assertIsNone(
                DeliveryStore(workspace / "delivery.json").get_session_target(
                    route.session_name,
                ),
            )
            recreated = await restarted.create_session(route.session_name)
            self.assertEqual(route.session_name, recreated.name)

    async def test_delivery_cleanup_failure_retries_when_core_is_already_missing(self) -> None:
        class FailOnceDeliveryStore(DeliveryStore):
            def __init__(self, path: Path) -> None:
                super().__init__(path)
                self.fail_next_forget = True

            def forget(self, session_name: str) -> None:
                if self.fail_next_forget:
                    self.fail_next_forget = False
                    raise OSError("delivery forget failed")
                super().forget(session_name)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            delivery_store = FailOnceDeliveryStore(workspace / "delivery.json")
            service = self._service(
                context,
                workspace,
                delivery_store=delivery_store,
            )
            created = await service.create_session("delivery-pending")
            delivery_store.remember(
                created.name,
                ChannelAddress(channel="discord", chat_id="77"),
            )
            try:
                with self.assertRaisesRegex(OSError, "delivery forget failed"):
                    await service.delete_session(created.name)
                with self.assertRaises(ValueError):
                    await service._session_service.load_session(created.name)

                self.assertTrue(await service.delete_session(created.name))
            finally:
                await context.coordinator.close()

            self.assertIsNone(delivery_store.get_session_target(created.name))
            recreated = await service.create_session(created.name)
            self.assertEqual(created.name, recreated.name)

    async def test_route_delete_uses_durable_lifecycle_and_returns_replacement(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            service = self._service(context, workspace)
            route_key = "discord__route-delete-result"
            current = await service.current_route_session(route_key)
            await service.load_or_create_session(current.session_name)
            try:
                result = await service.delete_current_route_session(route_key)
                with self.assertRaises(ValueError):
                    await service._session_service.load_session(
                        current.session_name,
                    )
            finally:
                await context.coordinator.close()

            self.assertEqual(current.session_name, result.deleted.session_name)
            self.assertNotEqual(current.session_name, result.current.session_name)

    async def test_restart_after_core_removal_does_not_replay_predelete_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            cleaned: list[str] = []
            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                delivery_store=DeliveryStore(workspace / "delivery.json"),
                session_cleanup=cleaned.append,
            )
            created = await service.create_session("core-removed-before-mark")
            try:
                service._deletion_journal.begin(created.name)
                await service._session_service.purge_session(created.name)
                await service.reconcile_pending_deletions()
                recreated = await service.create_session(created.name)
            finally:
                await context.coordinator.close()

            self.assertEqual([], cleaned)
            self.assertEqual(created.name, recreated.name)

    async def test_failed_startup_reconciliation_keeps_session_tombstoned(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)

            async def fail_cleanup(_session_name: str) -> None:
                raise OSError("memory cleanup unavailable")

            service = GatewaySessionService(
                SessionLifecycleService(
                    context.session_store,
                    context.agent_session_store,
                    coordinator=context.coordinator,
                ),
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_cleanup=fail_cleanup,
            )
            created = await service.create_session("startup-reconciliation-pending")
            try:
                service._deletion_journal.begin(created.name)
                await service.reconcile_pending_deletions()
                with self.assertRaises(SessionDeletionPendingError):
                    await service.load_session(created.name)
            finally:
                await context.coordinator.close()

    async def test_pending_deletion_is_hidden_and_not_selected_as_current(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            service = self._service(context, workspace)
            pending = await service.create_session("pending-current")
            service._deletion_journal.begin(pending.name)
            session_store.compare_and_set_current_session(pending.name, None)
            try:
                visible = await service.list_sessions()
                current = await service.load_current_session()
            finally:
                await context.coordinator.close()

            self.assertEqual([], visible)
            self.assertNotEqual(pending.name, current.name)
            self.assertEqual(current.name, session_store.get_current_session_name())
            self.assertTrue(session_store.has_session(pending.name))
            self.assertIsNotNone(service._deletion_journal.get(pending.name))

    async def test_unnamed_session_keeps_readable_time_based_name(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            service = self._service(context, workspace)
            try:
                created = await service.create_session()
            finally:
                await context.coordinator.close()

            self.assertRegex(
                created.name,
                r"^session-\d{8}-\d{6}-[0-9a-f]{8}$",
            )

    async def test_load_or_create_cannot_recreate_while_delete_is_pending(self) -> None:
        class BlockingLifecycleService(SessionLifecycleService):
            def __init__(self, *args, target_name: str, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.target_name = target_name
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def load_or_create_session(self, name: str):
                if name == self.target_name:
                    self.entered.set()
                    await self.release.wait()
                return await super().load_or_create_session(name)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            target_name = "locked-load-or-create"
            session_store.create_session(target_name)

            async def fail_finalizer(_session_name: str) -> None:
                raise OSError("finalizer failed")

            core = BlockingLifecycleService(
                context.session_store,
                context.agent_session_store,
                coordinator=context.coordinator,
                target_name=target_name,
            )
            service = GatewaySessionService(
                core,
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_finalizer=fail_finalizer,
            )
            operation = asyncio.create_task(
                service.load_or_create_session(target_name),
            )
            await core.entered.wait()
            deletion = asyncio.create_task(service.delete_session(target_name))
            try:
                await asyncio.sleep(0.02)
                self.assertFalse(deletion.done())
                core.release.set()
                loaded, delete_error = await asyncio.gather(
                    operation,
                    deletion,
                    return_exceptions=True,
                )
                self.assertEqual(target_name, loaded.name)
                self.assertIsInstance(delete_error, OSError)
                self.assertFalse(session_store.has_session(target_name))
                self.assertIsNotNone(service._deletion_journal.get(target_name))
                with self.assertRaises(SessionDeletionPendingError):
                    await service.load_or_create_session(target_name)
            finally:
                await context.coordinator.close()

    async def test_create_cannot_recreate_while_delete_is_pending(self) -> None:
        class BlockingLifecycleService(SessionLifecycleService):
            def __init__(self, *args, target_name: str, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                self.target_name = target_name
                self.entered = asyncio.Event()
                self.release = asyncio.Event()

            async def create_session(self, name: str | None = None):
                if name == self.target_name:
                    self.entered.set()
                    await self.release.wait()
                return await super().create_session(name)

        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            target_name = "locked-create"
            session_store.create_session(target_name)

            async def fail_finalizer(_session_name: str) -> None:
                raise OSError("finalizer failed")

            core = BlockingLifecycleService(
                context.session_store,
                context.agent_session_store,
                coordinator=context.coordinator,
                target_name=target_name,
            )
            service = GatewaySessionService(
                core,
                route_session_store=RouteSessionStore(
                    workspace / "route_sessions.json",
                ),
                session_finalizer=fail_finalizer,
            )
            operation = asyncio.create_task(service.create_session(target_name))
            await core.entered.wait()
            deletion = asyncio.create_task(service.delete_session(target_name))
            try:
                await asyncio.sleep(0.02)
                self.assertFalse(deletion.done())
                core.release.set()
                create_error, delete_error = await asyncio.gather(
                    operation,
                    deletion,
                    return_exceptions=True,
                )
                self.assertIsInstance(create_error, ValueError)
                self.assertIsInstance(delete_error, OSError)
                self.assertFalse(session_store.has_session(target_name))
                self.assertIsNotNone(service._deletion_journal.get(target_name))
                with self.assertRaises(SessionDeletionPendingError):
                    await service.create_session(target_name)
            finally:
                await context.coordinator.close()

    async def test_unnamed_create_skips_a_tombstoned_generated_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            service = self._service(context, workspace)
            blocked_name = "session-replacement-" + "a" * 32
            expected_name = "session-replacement-" + "b" * 32
            service._deletion_journal.begin(blocked_name)
            try:
                with patch(
                    "echobot.gateway.session_service.GatewaySessionService._replacement_session_name",
                    side_effect=(
                        blocked_name,
                        expected_name,
                    ),
                ):
                    created = await service.create_session()
            finally:
                await context.coordinator.close()

            self.assertEqual(expected_name, created.name)
            self.assertNotEqual(blocked_name, created.name)

    async def test_default_replacement_skips_a_tombstoned_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, session_store = build_test_runtime(workspace)
            session_store.create_session("default")
            service = self._service(context, workspace)
            blocked_name = "session-replacement-" + "c" * 32
            expected_name = "session-replacement-" + "d" * 32
            service._deletion_journal.begin(blocked_name)
            try:
                with patch(
                    "echobot.gateway.session_service.GatewaySessionService._replacement_session_name",
                    side_effect=(
                        blocked_name,
                        expected_name,
                    ),
                ):
                    self.assertTrue(await service.delete_session("default"))
            finally:
                await context.coordinator.close()

            self.assertFalse(session_store.has_session("default"))
            self.assertFalse(session_store.has_session(blocked_name))
            self.assertTrue(session_store.has_session(expected_name))

    async def test_corrupt_journal_fails_closed_at_service_construction(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = RouteSessionStore(workspace / "route_sessions.json")
            route_store.path.with_name("session_deletions.json").write_text(
                "not-json",
                encoding="utf-8",
            )
            try:
                with self.assertRaisesRegex(
                    SessionDeletionJournalError,
                    "journal is invalid",
                ):
                    self._service(context, workspace, route_store=route_store)
            finally:
                await context.coordinator.close()

    async def test_out_of_order_journal_stages_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace = Path(temp_dir)
            context, _session_store = build_test_runtime(workspace)
            route_store = RouteSessionStore(workspace / "route_sessions.json")
            route_store.path.with_name("session_deletions.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "deletions": {
                            "out-of-order": {
                                "session_name": "out-of-order",
                                "core_deleted": True,
                                "runtime_finalized": False,
                                "routes_cleaned": False,
                                "delivery_cleaned": True,
                            },
                        },
                    },
                ),
                encoding="utf-8",
            )
            try:
                with self.assertRaisesRegex(
                    SessionDeletionJournalError,
                    "journal is invalid",
                ):
                    self._service(context, workspace, route_store=route_store)
            finally:
                await context.coordinator.close()
