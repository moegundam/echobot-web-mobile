from __future__ import annotations

import asyncio
import logging

from collections.abc import Awaitable, Callable
from typing import Any

from ..channels import InboundMessage, MessageBus, OutboundMessage
from ..channels.types import DeliveryTarget
from ..commands.bindings import GatewayCommandContext, dispatch_gateway_command
from ..commands.route_sessions import parse_route_session_command
from ..concurrency import AsyncReentrantLock
from ..models import MessageContent, is_message_content_empty, message_content_to_text
from ..runtime.scheduled_tasks import (
    build_cron_job_executor as build_shared_cron_job_executor,
    build_heartbeat_executor as build_shared_heartbeat_executor,
)
from ..runtime.bootstrap import RuntimeContext
from ..orchestration import ConversationTurnRuntime
from ..session_policy import SessionExecutionPolicy
from ..runtime.session_service import SessionLifecycleService
from ..scheduling.heartbeat import (
    HeartbeatRuntimeContext,
    current_heartbeat_runtime,
)
from ..turn_inputs import (
    has_file_processing_capability,
    resolve_attachment_files,
    resolve_file_attachment_route_mode,
)
from .delivery import DeliveryStore
from .egress_policy import stamp_outbound_policy
from .inbound_scope import is_trusted_shared_session_request
from .route_sessions import RouteSessionStore
from .session_service import GatewaySessionService


logger = logging.getLogger(__name__)


StageEventPublisher = Callable[[str, OutboundMessage], Awaitable[None]]
RuntimeContextChangeNotifier = Callable[[str, str], Awaitable[None]]
ScheduledTurnRuntimeResolver = Callable[
    [str],
    Awaitable[ConversationTurnRuntime],
]
SessionPolicyResolver = Callable[
    [str],
    Awaitable[SessionExecutionPolicy],
]
SessionLifecycleResolver = Callable[[str], Awaitable[int]]


class GatewayRuntime:
    def __init__(
        self,
        context: RuntimeContext,
        bus: MessageBus,
        session_service: GatewaySessionService | None = None,
        delivery_store: DeliveryStore | None = None,
        route_session_store: RouteSessionStore | None = None,
        *,
        session_binding_lock: asyncio.Lock | AsyncReentrantLock | None = None,
        max_inflight_messages: int = 32,
        runtime_for_user: Callable[[str], Awaitable[Any]] | None = None,
        stage_event_publisher: StageEventPublisher | None = None,
        runtime_context_change_notifier: RuntimeContextChangeNotifier | None = None,
        scheduled_turn_runtime_resolver: ScheduledTurnRuntimeResolver | None = None,
        session_policy_resolver: SessionPolicyResolver | None = None,
        session_lifecycle_resolver: SessionLifecycleResolver | None = None,
        policy_scope_id: str = "",
    ) -> None:
        self._context = context
        self._bus = bus
        if session_service is None:
            delivery_store = delivery_store or DeliveryStore(
                context.workspace / ".echobot" / "delivery.json",
            )
            route_session_store = route_session_store or RouteSessionStore(
                context.workspace / ".echobot" / "route_sessions.json",
            )
            core_session_service = SessionLifecycleService(
                context.session_store,
                context.agent_session_store,
                coordinator=context.coordinator,
            )
            session_service = GatewaySessionService(
                core_session_service,
                route_session_store=route_session_store,
                delivery_store=delivery_store,
                session_binding_lock=session_binding_lock,
            )
        self._session_service = session_service
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._inflight_semaphore = asyncio.Semaphore(max(max_inflight_messages, 1))
        self._route_locks: dict[str, asyncio.Lock] = {}
        self._route_locks_guard = asyncio.Lock()
        self._runtime_for_user = runtime_for_user
        self._stage_event_publisher = stage_event_publisher
        self._runtime_context_change_notifier = runtime_context_change_notifier
        self._scheduled_turn_runtime_resolver = scheduled_turn_runtime_resolver
        self._session_policy_resolver = session_policy_resolver
        self._session_lifecycle_resolver = (
            session_lifecycle_resolver or self._context_lifecycle_generation
        )
        self._policy_scope_id = str(policy_scope_id or "").strip()
        self._scoped_gateways: dict[str, GatewayRuntime] = {}
        self._scoped_gateways_guard = asyncio.Lock()

    async def run(self) -> None:
        self._context.cron_service.on_job = self._build_cron_job_executor()
        if self._context.heartbeat_service is not None:
            self._context.heartbeat_service.on_execute = (
                self._build_heartbeat_executor()
            )
            self._context.heartbeat_service.on_notify = self._notify_latest
            self._context.heartbeat_service.runtime_resolver = (
                self._resolve_heartbeat_runtime
            )

        await self._context.cron_service.start()
        if self._context.heartbeat_service is not None:
            await self._context.heartbeat_service.start()

        logger.info("Gateway runtime started")
        try:
            while True:
                await self._inflight_semaphore.acquire()
                message = await self._bus.consume_inbound()
                task = asyncio.create_task(self._handle_inbound_message_task(message))
                self._inflight_tasks.add(task)
                task.add_done_callback(self._inflight_tasks.discard)
        finally:
            await self._shutdown()

    async def handle_inbound_message(self, message: InboundMessage) -> None:
        scoped_gateway = await self._scoped_gateway_for_message(message)
        if scoped_gateway is not None:
            await scoped_gateway.handle_inbound_message(message)
            return

        route_lock = await self._route_lock(message.route_key)
        async with route_lock:
            await self._handle_inbound_message(message)

    async def _handle_inbound_message_task(self, message: InboundMessage) -> None:
        try:
            await self.handle_inbound_message(message)
        finally:
            self._inflight_semaphore.release()

    async def _handle_inbound_message(self, message: InboundMessage) -> None:
        route_key = message.route_key
        delete_session_name = await self._route_delete_session_name(message)
        resolved_session_name, resolved_route_session, stage_session_name = (
            await self._resolve_inbound_session(message)
        )
        command_result = await dispatch_gateway_command(
            GatewayCommandContext(
                coordinator=self._context.coordinator,
                runtime_controls=self._context.runtime_controls,
                workspace=self._context.workspace,
                session_service=self._session_service,
                route_key=route_key,
                address=message.address,
                metadata=message.metadata,
                session_name=resolved_session_name,
                runtime_context_change_notifier=self._notify_runtime_context_changed,
            ),
            message.text,
        )
        if command_result is not None:
            if delete_session_name:
                await self._discard_async_results_for_session(
                    message,
                    delete_session_name,
                )
            if parse_route_session_command(message.text) is not None:
                current_route_session = (
                    await self._session_service.current_route_session(route_key)
                )
                await self._publish_external_outbound(
                    current_route_session.session_name,
                    OutboundMessage(
                        address=message.address,
                        text=command_result.text,
                        metadata=dict(message.metadata),
                    ),
                )
                return
            await self._session_service.remember_delivery_target(
                resolved_session_name,
                message.address,
                message.metadata,
            )
            await self._publish_assistant_outbound(
                resolved_session_name,
                OutboundMessage(
                    address=message.address,
                    text=command_result.text,
                    metadata=dict(message.metadata),
                ),
                stage_session_name=stage_session_name,
            )
            return

        route_session = resolved_route_session
        session_name = resolved_session_name
        await self._session_service.remember_delivery_target(
            session_name,
            message.address,
            message.metadata,
        )
        immediate_response_sent = asyncio.Event()
        try:
            image_urls = (
                list(message.image_urls)
                if self._context.supports_image_input
                else []
            )
            file_attachments = await _resolve_gateway_files(
                message,
                self._context.attachment_store,
                self._context.tool_workspace or self._context.workspace,
            )
            execution = await self._context.coordinator.handle_user_turn(
                session_name,
                message.text,
                image_urls=image_urls,
                file_attachments=file_attachments,
                route_mode=(
                    "chat_only"
                    if route_session is not None
                    else await self._resolve_effective_route_mode(
                        session_name,
                        has_file_attachments=bool(file_attachments),
                    )
                ),
                actor_user_id=self._context.owner_user_id,
                actor_role="user",
                completion_callback=self._completion_callback_for_session(
                    session_name,
                    immediate_response_sent=immediate_response_sent,
                    stage_session_name=stage_session_name,
                ),
            )
            content: MessageContent = execution.response_content
            if execution.delegated and not execution.completed:
                try:
                    if not is_message_content_empty(content):
                        await self._publish_assistant_outbound(
                            session_name,
                            OutboundMessage(
                                address=message.address,
                                content=content,
                                metadata=dict(message.metadata),
                            ),
                            stage_session_name=stage_session_name,
                        )
                finally:
                    immediate_response_sent.set()
                if route_session is not None:
                    await self._session_service.touch_route_session(
                        route_key,
                        route_session.session_name,
                        updated_at=execution.session.updated_at,
                    )
                return
            immediate_response_sent.set()
            if route_session is not None:
                await self._session_service.touch_route_session(
                    route_key,
                    route_session.session_name,
                    updated_at=execution.session.updated_at,
                )
            if is_message_content_empty(content):
                content = "Model returned no text content."
        except ValueError as exc:
            immediate_response_sent.set()
            content = str(exc)
        except RuntimeError as exc:
            immediate_response_sent.set()
            content = f"Request failed: {exc}"
        except Exception as exc:
            immediate_response_sent.set()
            logger.exception("Gateway request failed for session %s", session_name)
            content = f"Request failed: {exc or type(exc).__name__}"
        await self._publish_assistant_outbound(
            session_name,
            OutboundMessage(
                address=message.address,
                content=content,
                metadata=dict(message.metadata),
            ),
            stage_session_name=stage_session_name,
        )

    async def _load_requested_session(self, session_name: str):
        requested_session_name = str(session_name or "").strip()
        if not requested_session_name:
            return None
        try:
            return await self._session_service.load_session(requested_session_name)
        except ValueError:
            try:
                session = await self._session_service.load_or_create_session(
                    requested_session_name,
                )
                session = await self._context.coordinator.set_session_route_mode(
                    session.name,
                    "chat_only",
                )
                await self._notify_runtime_context_changed(
                    session.name,
                    "gateway_session_initialized",
                )
                return session
            except ValueError:
                return None

    async def _resolve_inbound_session(self, message: InboundMessage):
        requested_session_name = str(message.metadata.get("session_name") or "").strip()
        bound_session = None
        if requested_session_name:
            bound_session = await self._load_requested_session(requested_session_name)
        if bound_session is None:
            bound_session = await self._session_service.bound_session_for_channel(
                channel_type=message.address.channel,
                channel_integration_id=message.address.channel,
            )
        if bound_session is not None:
            return bound_session.name, None, bound_session.name
        route_session = await self._session_service.current_route_session(
            message.route_key,
        )
        # A channel default is a Stage mirror target, not shared conversation state.
        stage_session_name = str(
            message.metadata.get("channel_default_session_name") or "",
        ).strip()
        return route_session.session_name, route_session, stage_session_name

    def _completion_callback_for_session(
        self,
        session_name: str,
        *,
        immediate_response_sent: asyncio.Event | None = None,
        stage_session_name: str | None = None,
    ):
        async def notify(job) -> None:
            if immediate_response_sent is not None:
                await immediate_response_sent.wait()
            await self._publish_session_response(
                session_name,
                job.final_response_content,
                stage_session_name=stage_session_name,
                metadata={
                    "async_result": True,
                    "echobot_session_name": session_name,
                    "job_id": job.job_id,
                    "job_status": job.status,
                },
            )

        return notify

    async def _route_delete_session_name(self, message: InboundMessage) -> str:
        command = parse_route_session_command(message.text)
        if command is None or command.action != "delete":
            return ""

        current = await self._session_service.current_route_session(message.route_key)
        return current.session_name

    async def _discard_async_results_for_session(
        self,
        message: InboundMessage,
        session_name: str,
    ) -> None:
        await self._bus.discard_outbound(
            lambda outbound: (
                outbound.address == message.address
                and bool(outbound.metadata.get("async_result"))
                and outbound.metadata.get("echobot_session_name") == session_name
            )
        )

    def _build_cron_job_executor(self):
        return build_shared_cron_job_executor(
            self._context.session_runner,
            self._context.coordinator,
            self._notify_schedule,
            turn_runtime_resolver=self._scheduled_turn_runtime_resolver,
            owner_user_id=self._context.owner_user_id,
        )

    def _build_heartbeat_executor(self):
        return build_shared_heartbeat_executor(
            self._context.session_runner,
            owner_user_id=self._context.owner_user_id,
        )

    async def _resolve_heartbeat_runtime(
        self,
    ) -> HeartbeatRuntimeContext | None:
        if self._scheduled_turn_runtime_resolver is None:
            return None
        session_name = await self._session_service.get_latest_session_name()
        if not session_name:
            session_name = await self._session_service.get_current_session_name()
        if not session_name:
            return None
        turn_runtime = await self._scheduled_turn_runtime_resolver(session_name)
        return HeartbeatRuntimeContext(
            session_name=session_name,
            turn_runtime=turn_runtime,
        )

    async def _notify_session(
        self,
        session_name: str,
        content: MessageContent,
        *,
        kind: str,
        title: str,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> None:
        target = await self._session_service.get_session_target(session_name)
        await self._publish_notification(
            target,
            content,
            kind=kind,
            title=title,
            session_name=session_name,
            minimum_policy=minimum_policy,
        )

    async def _publish_session_response(
        self,
        session_name: str,
        content: MessageContent,
        *,
        metadata: dict[str, object] | None = None,
        stage_session_name: str | None = None,
    ) -> None:
        target = await self._session_service.get_session_target(session_name)
        if target is None:
            logger.info("[reply] %s", message_content_to_text(content))
            return
        next_metadata = dict(target.metadata)
        if metadata is not None:
            next_metadata.update(metadata)
        await self._publish_assistant_outbound(
            session_name,
            OutboundMessage(
                address=target.address,
                content=content,
                metadata=next_metadata,
            ),
            stage_session_name=stage_session_name,
        )

    async def _publish_assistant_outbound(
        self,
        session_name: str,
        outbound: OutboundMessage,
        *,
        stage_session_name: str | None = None,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> None:
        await self._publish_stage_event(
            stage_session_name or session_name,
            outbound,
        )
        await self._publish_external_outbound(
            session_name,
            outbound,
            minimum_policy=minimum_policy,
        )

    async def _publish_external_outbound(
        self,
        session_name: str,
        outbound: OutboundMessage,
        *,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> bool:
        lifecycle_generation = await self._active_lifecycle_generation(session_name)
        if lifecycle_generation is None:
            return False
        policy = await self._effective_session_policy(
            session_name,
            minimum_policy=minimum_policy,
        )
        if policy.privacy_mode:
            logger.info(
                "Privacy Mode suppressed external gateway delivery for session %s",
                session_name,
            )
            return False
        current_generation = await self._active_lifecycle_generation(session_name)
        if current_generation != lifecycle_generation:
            logger.info(
                "Session lifecycle changed before gateway queueing for %s",
                session_name,
            )
            return False
        stamp_outbound_policy(
            outbound,
            session_name=session_name,
            scope_id=self._policy_scope_id,
            policy=policy,
            lifecycle_generation=lifecycle_generation,
        )
        await self._bus.publish_outbound(outbound)
        return True

    async def _effective_session_policy(
        self,
        session_name: str,
        *,
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> SessionExecutionPolicy:
        current_policy = SessionExecutionPolicy(privacy_mode=True)
        if self._session_policy_resolver is not None:
            try:
                current_policy = await self._session_policy_resolver(session_name)
            except Exception:
                logger.exception(
                    "Failed to resolve gateway Session policy for %s",
                    session_name,
                )
                current_policy = SessionExecutionPolicy(privacy_mode=True)
        if minimum_policy is None:
            return current_policy
        return current_policy.strictest(minimum_policy)

    async def _active_lifecycle_generation(
        self,
        session_name: str,
    ) -> int | None:
        try:
            generation = await self._session_lifecycle_resolver(session_name)
        except Exception:
            logger.exception(
                "Failed to resolve gateway Session lifecycle for %s",
                session_name,
            )
            return None
        if isinstance(generation, bool) or not isinstance(generation, int):
            return None
        return generation if generation >= 0 else None

    async def _context_lifecycle_generation(self, session_name: str) -> int:
        deleted, generation = await self._context.coordinator.session_deletion_state(
            session_name,
        )
        if deleted:
            raise RuntimeError(f"Session is deleted: {session_name}")
        return int(generation)

    async def _publish_stage_event(
        self,
        session_name: str,
        outbound: OutboundMessage,
    ) -> None:
        if self._stage_event_publisher is None:
            return
        try:
            await self._stage_event_publisher(session_name, outbound)
        except Exception:
            logger.exception(
                "Failed to publish gateway response to stage for session %s",
                session_name,
            )

    async def _notify_runtime_context_changed(
        self,
        session_name: str,
        reason: str,
    ) -> None:
        if self._runtime_context_change_notifier is None:
            return
        try:
            await self._runtime_context_change_notifier(session_name, reason)
        except Exception:
            logger.exception(
                "Failed to publish runtime-context change for session %s",
                session_name,
            )

    async def _notify_latest(self, content: MessageContent) -> None:
        heartbeat_runtime = current_heartbeat_runtime()
        if heartbeat_runtime is not None:
            await self._notify_session(
                heartbeat_runtime.session_name,
                content,
                kind="heartbeat",
                title="Periodic check-in",
                minimum_policy=heartbeat_runtime.turn_runtime.policy,
            )
            return
        target = await self._session_service.get_latest_target()
        await self._publish_notification(
            target,
            content,
            kind="heartbeat",
            title="Periodic check-in",
        )

    async def _publish_notification(
        self,
        target: DeliveryTarget | None,
        content: MessageContent,
        *,
        kind: str,
        title: str,
        session_name: str = "",
        minimum_policy: SessionExecutionPolicy | None = None,
    ) -> None:
        if target is None:
            logger.info("[%s] %s", kind, title)
            text_content = message_content_to_text(content)
            for line in text_content.splitlines() or [text_content]:
                logger.info("[%s] %s", kind, line)
            return
        metadata = dict(target.metadata)
        metadata["scheduled"] = True
        metadata["schedule_kind"] = kind
        metadata["schedule_title"] = title
        outbound = OutboundMessage(
            address=target.address,
            content=content,
            metadata=metadata,
        )
        if session_name:
            await self._publish_external_outbound(
                session_name,
                outbound,
                minimum_policy=minimum_policy,
            )
            return
        logger.warning(
            "Suppressed external notification without a Session policy boundary",
        )

    async def _notify_schedule(
        self,
        session_name: str,
        kind: str,
        title: str,
        content: MessageContent,
        policy: SessionExecutionPolicy,
    ) -> None:
        await self._notify_session(
            session_name,
            content,
            kind=kind,
            title=title,
            minimum_policy=policy,
        )

    async def _resolve_effective_route_mode(
        self,
        session_name: str,
        *,
        has_file_attachments: bool,
    ):
        can_process_files = False
        current_route_mode = None
        if has_file_attachments:
            can_process_files = has_file_processing_capability(
                self._context.skill_registry,
                getattr(self._context, "tool_registry_factory", None),
                session_name,
            )
        if can_process_files:
            current_route_mode = await self._context.coordinator.current_route_mode(
                session_name,
            )

        return resolve_file_attachment_route_mode(
            requested_route_mode=None,
            current_route_mode=current_route_mode,
            has_file_attachments=has_file_attachments,
            can_process_files=can_process_files,
        )

    async def _shutdown(self) -> None:
        tasks = list(self._inflight_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self._context.cron_service.stop()
        if self._context.heartbeat_service is not None:
            await self._context.heartbeat_service.stop()
        await self._context.coordinator.close()
        if self._context.memory_support is not None:
            await self._context.memory_support.close()

    async def _route_lock(self, route_key: str) -> asyncio.Lock:
        async with self._route_locks_guard:
            lock = self._route_locks.get(route_key)
            if lock is None:
                lock = asyncio.Lock()
                self._route_locks[route_key] = lock
            return lock

    async def _scoped_gateway_for_message(
        self,
        message: InboundMessage,
    ) -> "GatewayRuntime | None":
        if self._runtime_for_user is None:
            return None
        user_id = str(message.address.user_id or "").strip()
        if not user_id:
            return None
        if await self._message_targets_shared_session(message):
            return None

        async with self._scoped_gateways_guard:
            gateway = self._scoped_gateways.get(user_id)
            if gateway is not None:
                return gateway

            runtime = await self._runtime_for_user(user_id)
            context = getattr(runtime, "context", None)
            session_service = getattr(runtime, "session_service", None)
            if context is None or session_service is None:
                raise RuntimeError("User-scoped gateway runtime is not ready")

            gateway = GatewayRuntime(
                context,
                self._bus,
                session_service=session_service,
                max_inflight_messages=1,
                stage_event_publisher=getattr(
                    runtime,
                    "publish_gateway_stage_event",
                    self._stage_event_publisher,
                ),
                runtime_context_change_notifier=getattr(
                    runtime,
                    "notify_session_runtime_context_changed",
                    self._runtime_context_change_notifier,
                ),
                scheduled_turn_runtime_resolver=getattr(
                    runtime,
                    "resolve_scheduled_turn_runtime",
                    None,
                ),
                session_policy_resolver=getattr(
                    runtime,
                    "resolve_session_execution_policy",
                    None,
                ),
                session_lifecycle_resolver=getattr(
                    runtime,
                    "resolve_session_lifecycle_generation",
                    None,
                ),
                policy_scope_id=user_id,
            )
            self._scoped_gateways[user_id] = gateway
            return gateway

    async def _message_targets_shared_session(self, message: InboundMessage) -> bool:
        if is_trusted_shared_session_request(message.metadata):
            return True
        bound_session = await self._session_service.bound_session_for_channel(
            channel_type=message.address.channel,
            channel_integration_id=message.address.channel,
        )
        return bound_session is not None


async def _resolve_gateway_files(
    message: InboundMessage,
    attachment_store,
    workspace,
) -> list[dict[str, object]]:
    if not message.files:
        return []

    return await asyncio.to_thread(
        resolve_attachment_files,
        attachment_store,
        workspace,
        message.files,
    )
