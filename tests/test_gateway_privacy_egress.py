from __future__ import annotations

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from echobot.channels import MessageBus, OutboundMessage
from echobot.channels.types import ChannelAddress, DeliveryTarget
from echobot.gateway import DeliveryStore, GatewayRuntime, RouteSessionStore
from echobot.gateway.egress_policy import (
    EGRESS_LIFECYCLE_GENERATION_KEY,
    EGRESS_SCOPE_METADATA_KEY,
    EGRESS_SESSION_METADATA_KEY,
    EGRESS_SNAPSHOT_METADATA_KEY,
    outbound_policy_allows_delivery,
)
from echobot.orchestration import ConversationTurnRuntime
from echobot.session_policy import SessionExecutionPolicy
from echobot.scheduling.heartbeat import (
    HeartbeatRuntimeContext,
    bind_heartbeat_runtime,
)

from test_gateway import build_test_runtime


def test_private_session_mirrors_stage_but_suppresses_external_delivery() -> None:
    asyncio.run(_private_session_mirrors_stage_but_suppresses_external_delivery())


async def _private_session_mirrors_stage_but_suppresses_external_delivery() -> None:
    with TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        context, _session_store = build_test_runtime(workspace)
        bus = MessageBus()
        stage_events: list[tuple[str, OutboundMessage]] = []

        async def private_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy(privacy_mode=True)

        async def publish_stage(session_name: str, outbound: OutboundMessage) -> None:
            stage_events.append((session_name, outbound))

        gateway = GatewayRuntime(
            context,
            bus,
            delivery_store=DeliveryStore(workspace / "delivery.json"),
            route_session_store=RouteSessionStore(workspace / "routes.json"),
            stage_event_publisher=publish_stage,
            session_policy_resolver=private_policy,
        )
        outbound = OutboundMessage(
            address=ChannelAddress(channel="telegram", chat_id="123"),
            text="private reply",
        )

        await gateway._publish_assistant_outbound("private", outbound)

    assert [(name, event.text) for name, event in stage_events] == [
        ("private", "private reply"),
    ]
    assert bus.outbound_size == 0


def test_normal_session_keeps_external_delivery() -> None:
    asyncio.run(_normal_session_keeps_external_delivery())


async def _normal_session_keeps_external_delivery() -> None:
    with TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        context, _session_store = build_test_runtime(workspace)
        bus = MessageBus()

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            session_policy_resolver=normal_policy,
        )
        await gateway._publish_assistant_outbound(
            "normal",
            OutboundMessage(
                address=ChannelAddress(channel="discord", chat_id="456"),
                text="normal reply",
            ),
        )

        queued = await bus.consume_outbound()

    assert queued.metadata == {}
    assert queued.delivery_policy[EGRESS_SESSION_METADATA_KEY] == "normal"
    assert queued.delivery_policy[EGRESS_SCOPE_METADATA_KEY] == ""
    assert queued.delivery_policy[EGRESS_LIFECYCLE_GENERATION_KEY] == 0
    assert queued.delivery_policy[EGRESS_SNAPSHOT_METADATA_KEY] == {
        "version": 1,
        "privacy_mode": False,
    }


def test_dispatch_rechecks_policy_after_message_was_queued() -> None:
    asyncio.run(_dispatch_rechecks_policy_after_message_was_queued())


async def _dispatch_rechecks_policy_after_message_was_queued() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            session_policy_resolver=normal_policy,
        )
        await gateway._publish_assistant_outbound(
            "policy-changed",
            OutboundMessage(
                address=ChannelAddress(channel="telegram", chat_id="123"),
                text="must remain local",
            ),
        )
        queued = await bus.consume_outbound()

        async def private_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy(privacy_mode=True)

        async def same_lifecycle(_session_name: str) -> int | None:
            return 0

        allowed = await outbound_policy_allows_delivery(
            queued,
            shared_resolver=private_policy,
            shared_lifecycle_resolver=same_lifecycle,
        )

    assert allowed is False


def test_dispatch_uses_scoped_policy_resolver_for_user_runtime() -> None:
    asyncio.run(_dispatch_uses_scoped_policy_resolver_for_user_runtime())


async def _dispatch_uses_scoped_policy_resolver_for_user_runtime() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            session_policy_resolver=normal_policy,
            policy_scope_id="user-123",
        )
        await gateway._publish_assistant_outbound(
            "scoped-session",
            OutboundMessage(
                address=ChannelAddress(channel="discord", chat_id="456"),
                text="scoped reply",
            ),
        )
        queued = await bus.consume_outbound()
        shared_calls: list[str] = []
        scoped_calls: list[tuple[str, str]] = []

        async def shared_policy(session_name: str) -> SessionExecutionPolicy:
            shared_calls.append(session_name)
            return SessionExecutionPolicy()

        async def scoped_policy(
            scope_id: str,
            session_name: str,
        ) -> SessionExecutionPolicy:
            scoped_calls.append((scope_id, session_name))
            return SessionExecutionPolicy()

        async def shared_lifecycle(_session_name: str) -> int | None:
            return 0

        async def scoped_lifecycle(
            _scope_id: str,
            _session_name: str,
        ) -> int | None:
            return 0

        allowed = await outbound_policy_allows_delivery(
            queued,
            shared_resolver=shared_policy,
            scoped_resolver=scoped_policy,
            shared_lifecycle_resolver=shared_lifecycle,
            scoped_lifecycle_resolver=scoped_lifecycle,
        )

    assert allowed is True
    assert shared_calls == []
    assert scoped_calls == [("user-123", "scoped-session")]


def test_dispatch_rejects_unstamped_outbound_message() -> None:
    asyncio.run(_dispatch_rejects_unstamped_outbound_message())


async def _dispatch_rejects_unstamped_outbound_message() -> None:
    async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
        return SessionExecutionPolicy()

    allowed = await outbound_policy_allows_delivery(
        OutboundMessage(
            address=ChannelAddress(channel="telegram", chat_id="123"),
            text="missing policy proof",
        ),
        shared_resolver=normal_policy,
        shared_lifecycle_resolver=lambda _session_name: _async_value(0),
    )

    assert allowed is False


def test_dispatch_rejects_message_from_previous_session_lifecycle() -> None:
    asyncio.run(_dispatch_rejects_message_from_previous_session_lifecycle())


async def _dispatch_rejects_message_from_previous_session_lifecycle() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            session_policy_resolver=normal_policy,
        )
        await gateway._publish_assistant_outbound(
            "recreated",
            OutboundMessage(
                address=ChannelAddress(channel="telegram", chat_id="123"),
                text="stale reply",
            ),
        )
        queued = await bus.consume_outbound()
        generation = await context.coordinator.mark_session_deleted("recreated")
        restored = await context.coordinator.restore_session(
            "recreated",
            expected_deletion_generation=generation,
        )
        assert restored is True

        async def current_lifecycle(session_name: str) -> int | None:
            deleted, current_generation = (
                await context.coordinator.session_deletion_state(session_name)
            )
            return None if deleted else current_generation

        allowed = await outbound_policy_allows_delivery(
            queued,
            shared_resolver=normal_policy,
            shared_lifecycle_resolver=current_lifecycle,
        )

    assert allowed is False


async def _async_value(value):
    return value


def test_scheduled_saved_private_policy_cannot_be_relaxed_before_delivery() -> None:
    asyncio.run(_scheduled_saved_private_policy_cannot_be_relaxed_before_delivery())


async def _scheduled_saved_private_policy_cannot_be_relaxed_before_delivery() -> None:
    with TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        context, _session_store = build_test_runtime(workspace)
        bus = MessageBus()
        delivery_store = DeliveryStore(workspace / "delivery.json")
        delivery_store.remember(
            "scheduled",
            ChannelAddress(channel="telegram", chat_id="123"),
        )

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            delivery_store=delivery_store,
            route_session_store=RouteSessionStore(workspace / "routes.json"),
            session_policy_resolver=normal_policy,
        )

        await gateway._notify_schedule(
            "scheduled",
            "cron",
            "private job",
            "must remain local",
            SessionExecutionPolicy(privacy_mode=True),
        )

    assert bus.outbound_size == 0


def test_policy_resolution_failure_suppresses_external_delivery() -> None:
    asyncio.run(_policy_resolution_failure_suppresses_external_delivery())


async def _policy_resolution_failure_suppresses_external_delivery() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()

        async def broken_policy(_session_name: str) -> SessionExecutionPolicy:
            raise RuntimeError("policy store unavailable")

        gateway = GatewayRuntime(
            context,
            bus,
            session_policy_resolver=broken_policy,
        )
        await gateway._publish_assistant_outbound(
            "unknown",
            OutboundMessage(
                address=ChannelAddress(channel="telegram", chat_id="123"),
                text="must not leave",
            ),
        )

    assert bus.outbound_size == 0


def test_missing_policy_resolver_suppresses_external_delivery() -> None:
    asyncio.run(_missing_policy_resolver_suppresses_external_delivery())


async def _missing_policy_resolver_suppresses_external_delivery() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()
        gateway = GatewayRuntime(context, bus)

        delivered = await gateway._publish_external_outbound(
            "unresolved",
            OutboundMessage(
                address=ChannelAddress(channel="telegram", chat_id="123"),
                text="must not leave",
            ),
        )

    assert delivered is False
    assert bus.outbound_size == 0


def test_notification_without_session_is_suppressed() -> None:
    asyncio.run(_notification_without_session_is_suppressed())


async def _notification_without_session_is_suppressed() -> None:
    with TemporaryDirectory() as temp_dir:
        context, _session_store = build_test_runtime(Path(temp_dir))
        bus = MessageBus()
        gateway = GatewayRuntime(context, bus)

        await gateway._publish_notification(
            DeliveryTarget(
                address=ChannelAddress(channel="telegram", chat_id="123"),
            ),
            "must not leave",
            kind="heartbeat",
            title="No Session",
        )

    assert bus.outbound_size == 0


def test_heartbeat_resolves_latest_delivery_session_runtime() -> None:
    asyncio.run(_heartbeat_resolves_latest_delivery_session_runtime())


async def _heartbeat_resolves_latest_delivery_session_runtime() -> None:
    with TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        context, _session_store = build_test_runtime(workspace)
        delivery_store = DeliveryStore(workspace / "delivery.json")
        delivery_store.remember(
            "latest-session",
            ChannelAddress(channel="telegram", chat_id="123"),
        )
        runtime = ConversationTurnRuntime(
            policy=SessionExecutionPolicy(privacy_mode=True),
        )

        async def resolve(session_name: str) -> ConversationTurnRuntime:
            assert session_name == "latest-session"
            return runtime

        gateway = GatewayRuntime(
            context,
            MessageBus(),
            delivery_store=delivery_store,
            route_session_store=RouteSessionStore(workspace / "routes.json"),
            scheduled_turn_runtime_resolver=resolve,
        )

        heartbeat_runtime = await gateway._resolve_heartbeat_runtime()

    assert heartbeat_runtime is not None
    assert heartbeat_runtime.session_name == "latest-session"
    assert heartbeat_runtime.turn_runtime is runtime


def test_private_heartbeat_notification_stays_off_external_gateway() -> None:
    asyncio.run(_private_heartbeat_notification_stays_off_external_gateway())


async def _private_heartbeat_notification_stays_off_external_gateway() -> None:
    with TemporaryDirectory() as temp_dir:
        workspace = Path(temp_dir)
        context, _session_store = build_test_runtime(workspace)
        bus = MessageBus()
        delivery_store = DeliveryStore(workspace / "delivery.json")
        delivery_store.remember(
            "private-heartbeat",
            ChannelAddress(channel="telegram", chat_id="123"),
        )

        async def normal_policy(_session_name: str) -> SessionExecutionPolicy:
            return SessionExecutionPolicy()

        gateway = GatewayRuntime(
            context,
            bus,
            delivery_store=delivery_store,
            route_session_store=RouteSessionStore(workspace / "routes.json"),
            session_policy_resolver=normal_policy,
        )
        heartbeat_runtime = HeartbeatRuntimeContext(
            session_name="private-heartbeat",
            turn_runtime=ConversationTurnRuntime(
                policy=SessionExecutionPolicy(privacy_mode=True),
            ),
        )

        with bind_heartbeat_runtime(heartbeat_runtime):
            await gateway._notify_latest("local check complete")

    assert bus.outbound_size == 0
