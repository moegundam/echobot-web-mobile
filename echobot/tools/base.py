from __future__ import annotations

import json
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..models import (
    LLMMessage,
    LLMTool,
    MessageContent,
    MessageContentBlock,
    ToolCall,
    message_content_blocks,
    normalize_image_input,
    normalize_message_content,
)
from .approvals import (
    ApprovalRequestStore,
    ApprovalValidationError,
    tool_arguments_sha256,
)
from .policy import (
    bind_tool_execution_context,
    ToolDescriptor,
    ToolExecutionContext,
    ToolPolicy,
    ToolPolicyOutcome,
)


ToolPayload = str | int | float | bool | None | dict[str, Any] | list[Any]


@dataclass(slots=True)
class ToolTraceEvent:
    event: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolLoopControl:
    action: str
    status: str = "completed"
    response_content: MessageContent = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolExecutionOutput:
    data: ToolPayload
    promoted_image_urls: list[dict[str, str]] = field(default_factory=list)
    outbound_content_blocks: list[MessageContentBlock] = field(default_factory=list)
    trace_events: list[ToolTraceEvent] = field(default_factory=list)
    control: ToolLoopControl | None = None


ToolOutput = ToolPayload | ToolExecutionOutput


@dataclass(slots=True)
class ToolResult:
    call_id: str
    tool_name: str
    content: str
    is_error: bool = False
    promoted_image_urls: list[dict[str, str]] = field(default_factory=list)
    outbound_content_blocks: list[MessageContentBlock] = field(default_factory=list)
    trace_events: list[ToolTraceEvent] = field(default_factory=list)
    control: ToolLoopControl | None = None

    def to_message(self) -> LLMMessage:
        return LLMMessage(
            role="tool",
            content=self.content,
            tool_call_id=self.call_id,
        )


class BaseTool(ABC):
    name: str
    description: str
    parameters: dict[str, Any]
    tool_descriptor: ToolDescriptor | None = None

    def to_llm_tool(self) -> LLMTool:
        return LLMTool(
            name=self.name,
            description=self.description,
            parameters=self.parameters,
        )

    @abstractmethod
    async def run(self, arguments: dict[str, Any]) -> ToolOutput:
        raise NotImplementedError


class ToolRegistry:
    def __init__(
        self,
        tools: Sequence[BaseTool] | None = None,
        *,
        policy: ToolPolicy | None = None,
        execution_context: ToolExecutionContext | None = None,
        approval_store: ApprovalRequestStore | None = None,
    ) -> None:
        self._tools: dict[str, BaseTool] = {}
        self._policy = policy
        self._execution_context = execution_context
        self._approval_store = approval_store

        if tools:
            for tool in tools:
                self.register(tool)

    def register(self, tool: BaseTool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool name: {tool.name}")

        self._tools[tool.name] = tool

    def get(self, name: str) -> BaseTool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def copy(self) -> "ToolRegistry":
        return ToolRegistry(
            list(self._tools.values()),
            policy=self._policy,
            execution_context=self._execution_context,
            approval_store=self._approval_store,
        )

    def with_execution_context(
        self,
        context: ToolExecutionContext,
    ) -> "ToolRegistry":
        return ToolRegistry(
            list(self._tools.values()),
            policy=self._policy,
            execution_context=context,
            approval_store=self._approval_store,
        )

    def for_step(self, step: int) -> "ToolRegistry":
        if self._execution_context is None:
            return self.copy()
        return self.with_execution_context(
            self._execution_context.with_step(step)
        )

    def register_many(self, tools: Sequence[BaseTool]) -> None:
        for tool in tools:
            self.register(tool)

    def to_llm_tools(self) -> list[LLMTool]:
        return [
            tool.to_llm_tool()
            for tool in self._tools.values()
            if self._is_visible_to_model(tool)
        ]

    def descriptors(self) -> list[ToolDescriptor]:
        return [
            tool.tool_descriptor or ToolDescriptor(name=tool.name)
            for tool in self._tools.values()
        ]

    def _is_visible_to_model(self, tool: BaseTool) -> bool:
        if self._policy is None:
            return True
        if self._execution_context is None:
            return False
        descriptor = tool.tool_descriptor or ToolDescriptor(name=tool.name)
        if descriptor.name != tool.name:
            return False
        decision = self._policy.evaluate(descriptor, self._execution_context)
        return decision.outcome is not ToolPolicyOutcome.DENY

    async def execute(self, tool_call: ToolCall) -> ToolResult:
        tool = self.get(tool_call.name)
        if tool is None:
            return self._error_result(tool_call, f"Tool not found: {tool_call.name}")

        try:
            arguments = _parse_arguments(tool_call.arguments)
        except ValueError as exc:
            return self._error_result(tool_call, str(exc))

        policy_result = await self._authorize(tool, tool_call, arguments)
        if policy_result is not None:
            return policy_result

        try:
            with bind_tool_execution_context(self._execution_context):
                output = await tool.run(arguments)
        except Exception as exc:
            return self._error_result(tool_call, str(exc))

        execution_output = _normalize_execution_output(output)
        return ToolResult(
            call_id=tool_call.id,
            tool_name=tool_call.name,
            content=_build_payload(execution_output.data),
            promoted_image_urls=execution_output.promoted_image_urls,
            outbound_content_blocks=execution_output.outbound_content_blocks,
            trace_events=execution_output.trace_events,
            control=execution_output.control,
        )

    async def _authorize(
        self,
        tool: BaseTool,
        tool_call: ToolCall,
        arguments: dict[str, Any],
    ) -> ToolResult | None:
        if self._policy is None:
            return None
        if self._execution_context is None:
            return self._error_result(
                tool_call,
                "Tool execution context is required by runtime policy.",
            )

        descriptor = tool.tool_descriptor or ToolDescriptor(name=tool.name)
        if descriptor.name != tool.name:
            return self._error_result(
                tool_call,
                "Tool descriptor name does not match the registered tool.",
            )
        decision = self._policy.evaluate(descriptor, self._execution_context)
        if decision.outcome is ToolPolicyOutcome.DENY:
            return self._error_result(tool_call, decision.reason)
        if decision.outcome is ToolPolicyOutcome.ALLOW:
            return None
        if self._approval_store is None:
            return self._error_result(
                tool_call,
                "Approval storage is unavailable; the tool is blocked.",
            )

        arguments_sha256 = tool_arguments_sha256(arguments)
        approval_id = self._execution_context.approval_id
        if approval_id:
            try:
                await self._approval_store.consume(
                    approval_id,
                    context=self._execution_context,
                    tool_call_id=tool_call.id,
                    tool_name=tool_call.name,
                    arguments_sha256=arguments_sha256,
                )
            except ApprovalValidationError as exc:
                return self._error_result(tool_call, str(exc))
            return None

        request = await self._approval_store.create(
            context=self._execution_context,
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            arguments_sha256=arguments_sha256,
            required_actor_role=self._policy.approval_actor_role(descriptor),
        )
        approval_metadata = {
            "approval_id": request.approval_id,
            "tool_name": tool_call.name,
            "tool_call_id": tool_call.id,
            "arguments_sha256": arguments_sha256,
            "step_id": request.step_id,
            "run_id": request.run_id,
            "required_actor_role": request.required_actor_role,
            "expires_at": request.expires_at,
        }
        return ToolResult(
            call_id=tool_call.id,
            tool_name=tool_call.name,
            content=_build_payload(
                {
                    "status": "approval_required",
                    "approval_id": request.approval_id,
                    "tool_name": tool_call.name,
                }
            ),
            control=ToolLoopControl(
                action="request_approval",
                status="waiting_for_approval",
                response_content="Tool execution is waiting for operator approval.",
                metadata=approval_metadata,
            ),
        )

    async def execute_tool_calls(
        self,
        tool_calls: Sequence[ToolCall],
    ) -> list[ToolResult]:
        results: list[ToolResult] = []
        for tool_call in tool_calls:
            result = await self.execute(tool_call)
            results.append(result)
            if result.control is not None:
                break

        return results

    def _error_result(self, tool_call: ToolCall, message: str) -> ToolResult:
        return ToolResult(
            call_id=tool_call.id,
            tool_name=tool_call.name,
            content=_build_payload({"error": message}, is_error=True),
            is_error=True,
        )


def _parse_arguments(raw_arguments: str) -> dict[str, Any]:
    cleaned = raw_arguments.strip()
    if not cleaned:
        return {}

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON tool arguments: {exc.msg}") from exc

    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must be a JSON object")

    return parsed


def _normalize_execution_output(output: ToolOutput) -> ToolExecutionOutput:
    if isinstance(output, ToolExecutionOutput):
        return ToolExecutionOutput(
            data=output.data,
            promoted_image_urls=_normalize_promoted_images(output.promoted_image_urls),
            outbound_content_blocks=_normalize_outbound_content_blocks(
                output.outbound_content_blocks
            ),
            trace_events=_normalize_trace_events(output.trace_events),
            control=_normalize_tool_loop_control(output.control),
        )

    return ToolExecutionOutput(data=output)


def _normalize_promoted_images(
    values: list[dict[str, str]],
) -> list[dict[str, str]]:
    normalized_images: list[dict[str, str]] = []
    for value in values:
        normalized = normalize_image_input(value)
        if normalized is not None:
            normalized_images.append(normalized)
    return normalized_images


def _normalize_outbound_content_blocks(
    values: list[MessageContentBlock],
) -> list[MessageContentBlock]:
    normalized_blocks: list[MessageContentBlock] = []
    for block in values:
        normalized_blocks.extend(message_content_blocks([block]))
    return normalized_blocks


def _normalize_trace_events(
    values: list[ToolTraceEvent],
) -> list[ToolTraceEvent]:
    normalized_events: list[ToolTraceEvent] = []
    for value in values:
        event_name = str(value.event or "").strip()
        if not event_name:
            continue
        normalized_events.append(
            ToolTraceEvent(
                event=event_name,
                data=dict(value.data or {}),
            )
        )
    return normalized_events


def _normalize_tool_loop_control(
    value: ToolLoopControl | None,
) -> ToolLoopControl | None:
    if value is None:
        return None

    action = str(value.action or "").strip()
    if not action:
        return None

    return ToolLoopControl(
        action=action,
        status=str(value.status or "").strip() or "completed",
        response_content=normalize_message_content(value.response_content),
        metadata=dict(value.metadata or {}),
    )


def _build_payload(data: ToolPayload, *, is_error: bool = False) -> str:
    payload: dict[str, Any] = {
        "ok": not is_error,
        "result": data,
    }

    if is_error and isinstance(data, dict) and "error" in data:
        payload = {
            "ok": False,
            "error": data["error"],
        }

    return json.dumps(payload, ensure_ascii=False)
