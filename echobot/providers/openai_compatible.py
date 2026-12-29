from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib import error, request

from ..attachments import ATTACHMENT_URL_PREFIX, AttachmentStore
from ..models import (
    FILE_ATTACHMENT_CONTENT_BLOCK_TYPE,
    LLMMessage,
    LLMResponse,
    LLMTool,
    LLMUsage,
    ToolCall,
    file_attachment_summary,
    message_content_to_text,
    normalize_message_content,
)
from ..security import sanitize_for_persistence
from ..network.http import open_http_url
from .base import LLMProvider
from .local_models import check_endpoint, local_endpoint, local_inference

logger = logging.getLogger(__name__)
_THINKING_TAG_PATTERN = re.compile(r"<think>(.*?)</think>", re.DOTALL)
_REASONING_RESPONSE_FIELDS = ("reasoning_content", "reasoning")
_DEFAULT_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_TIMEOUT_SECONDS = 60.0
_THINK_OPEN_TAG = "<think>"
_THINK_CLOSE_TAG = "</think>"


class _ThinkingTagStreamFilter:
    def __init__(self) -> None:
        self._buffer = ""
        self._inside_thinking = False

    def feed(self, chunk: str) -> str:
        self._buffer += chunk
        visible_parts: list[str] = []

        while self._buffer:
            marker = _THINK_CLOSE_TAG if self._inside_thinking else _THINK_OPEN_TAG
            marker_index = self._buffer.find(marker)
            if marker_index >= 0:
                if not self._inside_thinking:
                    visible_parts.append(self._buffer[:marker_index])
                self._buffer = self._buffer[marker_index + len(marker) :]
                self._inside_thinking = not self._inside_thinking
                continue

            retained_length = _partial_marker_suffix_length(self._buffer, marker)
            consumable_length = len(self._buffer) - retained_length
            if not self._inside_thinking and consumable_length:
                visible_parts.append(self._buffer[:consumable_length])
            self._buffer = self._buffer[consumable_length:]
            break

        return "".join(visible_parts)

    def flush(self) -> str:
        visible = "" if self._inside_thinking else self._buffer
        self._buffer = ""
        return visible


def _partial_marker_suffix_length(value: str, marker: str) -> int:
    maximum = min(len(value), len(marker) - 1)
    for length in range(maximum, 0, -1):
        if value.endswith(marker[:length]):
            return length
    return 0


@dataclass(slots=True)
class OpenAICompatibleSettings:
    api_key: str
    model: str
    base_url: str = _DEFAULT_BASE_URL
    timeout: float = _DEFAULT_TIMEOUT_SECONDS
    extra_headers: dict[str, str] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)
    require_private_network: bool = False
    allow_local_fallback: bool = True

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        *,
        prefix: str = "LLM_",
        allow_unconfigured: bool = False,
    ) -> "OpenAICompatibleSettings":
        source = os.environ if env is None else env
        api_key_name = f"{prefix}API_KEY"
        model_name = f"{prefix}MODEL"
        base_url_name = f"{prefix}BASE_URL"
        timeout_name = f"{prefix}TIMEOUT"

        extra_body_name = f"{prefix}EXTRA_BODY"

        if allow_unconfigured:
            api_key = _get_optional_env(source, api_key_name, default="") or ""
            model = _get_optional_env(source, model_name, default="") or ""
        else:
            api_key = _get_required_env(source, api_key_name)
            model = _get_required_env(source, model_name)
        base_url = _get_optional_env(source, base_url_name, default=_DEFAULT_BASE_URL)
        timeout_text = _get_optional_env(
            source,
            timeout_name,
            default=str(_DEFAULT_TIMEOUT_SECONDS),
        )
        extra_body_text = _get_optional_env(source, extra_body_name)

        try:
            timeout = float(timeout_text)
        except ValueError as exc:
            raise ValueError(f"{timeout_name} must be a number") from exc

        extra_body: dict[str, Any] = {}
        if extra_body_text is not None:
            try:
                parsed = json.loads(extra_body_text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{extra_body_name} must be valid JSON") from exc
            if not isinstance(parsed, dict):
                raise ValueError(f"{extra_body_name} must be a JSON object")
            extra_body = parsed

        return cls(
            api_key=api_key,
            model=model,
            base_url=base_url,
            timeout=timeout,
            extra_body=extra_body,
        )


class OpenAICompatibleProvider(LLMProvider):
    def __init__(
        self,
        settings: OpenAICompatibleSettings,
        *,
        attachment_store: AttachmentStore | None = None,
    ) -> None:
        self.settings = settings
        self._attachment_store = attachment_store

    def for_private_network_only(self) -> "OpenAICompatibleProvider":
        return OpenAICompatibleProvider(
            OpenAICompatibleSettings(
                api_key=self.settings.api_key,
                model=self.settings.model,
                base_url=self.settings.base_url,
                timeout=self.settings.timeout,
                extra_headers=dict(self.settings.extra_headers),
                extra_body=dict(self.settings.extra_body),
                require_private_network=True,
                allow_local_fallback=self.settings.allow_local_fallback,
            ),
            attachment_store=self._attachment_store,
        )

    @property
    def private_network_enforced(self) -> bool:
        return self.settings.require_private_network

    async def generate(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMTool] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        self._ensure_configured()
        payload = await self._build_payload_for_request(
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )

        if self._is_local_endpoint():
            stop = threading.Event()
            try:
                response_data = await asyncio.to_thread(self._local_response, payload, stop)
            finally:
                stop.set()
        else:
            response_data = await asyncio.to_thread(self._post_json, payload)
        return self._parse_response(response_data)

    async def stream_generate(
        self,
        messages: list[LLMMessage],
        *,
        tools: list[LLMTool] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncIterator[str]:
        self._ensure_configured()
        if tools:
            response = await self.generate(
                messages,
                tools=tools,
                tool_choice=tool_choice,
                temperature=temperature,
                max_tokens=max_tokens,
            )
            content = message_content_to_text(response.message.content)
            if content:
                yield content
            return

        payload = await self._build_payload_for_request(
            messages=messages,
            tools=None,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        payload["stream"] = True

        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[object] = asyncio.Queue()
        # Bound queued events *and* callbacks awaiting the event loop. A blocked
        # provider thread must observe cancellation even when the queue is full.
        capacity = threading.BoundedSemaphore(32)
        stream_end = object()
        stop = threading.Event()
        local = self._is_local_endpoint()

        # Wake immediately for the first token. If the loop is still busy,
        # transfer the rest of that burst in the same callback. Each item
        # keeps its capacity permit until consumed, including errors and EOF.
        pending: list[object] = []
        pending_lock = threading.Lock()

        def flush_pending() -> None:
            nonlocal pending
            with pending_lock:
                batch, pending = pending, []
            for value in batch:
                queue.put_nowait(value)

        def deliver(value: object) -> bool:
            while not stop.is_set():
                if capacity.acquire(timeout=0.1):
                    if stop.is_set() or loop.is_closed():
                        return False
                    with pending_lock:
                        wake = not pending
                        pending.append(value)
                    if wake:
                        loop.call_soon_threadsafe(flush_pending)
                    return True
            return False

        def worker() -> None:
            try:
                if local:
                    private = self.for_private_network_only()
                    chunks = local_inference(payload, private._stream_text_chunks, stop,
                                             allow_fallback=self.settings.allow_local_fallback)
                else:
                    chunks = self._stream_text_chunks(payload)
                for chunk in chunks:
                    if not deliver(chunk):
                        break
            except Exception as exc:  # pragma: no cover - thread forwarding
                deliver(exc)
            finally:
                deliver(stream_end)

        thread = threading.Thread(
            target=worker,
            name="echobot-openai-stream",
            daemon=True,
        )
        thread.start()

        try:
            thinking_filter = _ThinkingTagStreamFilter()
            while True:
                item = await queue.get()
                capacity.release()
                if item is stream_end:
                    break
                if isinstance(item, Exception):
                    raise item
                visible_chunk = thinking_filter.feed(str(item))
                if visible_chunk:
                    yield visible_chunk

            trailing_text = thinking_filter.flush()
            if trailing_text:
                yield trailing_text
        finally:
            stop.set()

    async def _build_payload_for_request(
        self,
        *,
        messages: list[LLMMessage],
        tools: list[LLMTool] | None,
        tool_choice: str | dict[str, Any] | None,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        """Build text-only requests in the event loop, offloading attachment reads.

        Normal chat turns contain text messages only.  Their payload construction
        is small and does not perform I/O, so avoiding a thread-pool handoff
        reduces local request overhead.  A list-valued message can contain an
        image attachment, whose data URL is read from disk, and remains on the
        worker thread to protect the event loop.
        """
        arguments = {
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if (not tools and len(messages) <= 32
                and all(isinstance(m.content, str) and len(m.content) <= 4096
                        and not m.tool_calls for m in messages)):
            return self._build_payload(**arguments)
        return await asyncio.to_thread(self._build_payload, **arguments)

    def _is_local_endpoint(self) -> bool:
        base = local_endpoint()
        if not base or self.settings.base_url.rstrip("/") != base:
            return False
        check_endpoint(base)
        return True

    def _local_response(self, payload: dict[str, Any], stop: threading.Event) -> dict[str, Any]:
        private = self.for_private_network_only()

        def send(body: dict[str, Any]) -> Iterator[dict[str, Any]]:
            yield private._post_json(body)

        result = next(local_inference(payload, send, stop,
                                      allow_fallback=self.settings.allow_local_fallback), None)
        if result is None:
            raise RuntimeError("Local model request cancelled")
        return result

    def _build_payload(
        self,
        *,
        messages: list[LLMMessage],
        tools: list[LLMTool] | None,
        tool_choice: str | dict[str, Any] | None,
        temperature: float | None,
        max_tokens: int | None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.settings.model,
            "messages": [
                self._message_payload(message)
                for message in _merge_system_messages(messages)
            ],
        }

        if tools:
            payload["tools"] = [tool.to_dict() for tool in tools]
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        if temperature is not None:
            payload["temperature"] = temperature
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        if self.settings.extra_body:
            payload.update(self.settings.extra_body)

        return payload

    def _message_payload(self, message: LLMMessage) -> dict[str, Any]:
        payload = message.to_dict()
        content = payload.get("content")
        if not isinstance(content, list):
            return payload

        resolved_content: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict):
                continue

            block_type = str(block.get("type", "")).strip()
            if block_type == FILE_ATTACHMENT_CONTENT_BLOCK_TYPE:
                file_attachment = block.get("file_attachment")
                if not isinstance(file_attachment, dict):
                    continue
                attachment_text = self._file_attachment_text(file_attachment)
                if attachment_text:
                    resolved_content.append(
                        {
                            "type": "text",
                            "text": attachment_text,
                        }
                    )
                continue

            if block_type != "image_url":
                resolved_content.append(dict(block))
                continue

            image_url = block.get("image_url")
            if not isinstance(image_url, dict):
                resolved_content.append(dict(block))
                continue

            resolved_content.append(
                {
                    "type": "image_url",
                    "image_url": {
                        "url": self._resolve_image_url(image_url),
                    },
                }
            )

        payload["content"] = resolved_content
        return payload

    def _resolve_image_url(self, image_url: dict[str, Any]) -> str:
        attachment_id = str(image_url.get("attachment_id", "")).strip()
        raw_url = str(image_url.get("url", "")).strip()

        if not attachment_id and raw_url.startswith(ATTACHMENT_URL_PREFIX):
            attachment_id = raw_url.removeprefix(ATTACHMENT_URL_PREFIX)

        if attachment_id:
            if self._attachment_store is None:
                raise RuntimeError("Image attachments require an attachment store")
            return self._attachment_store.image_attachment_data_url(attachment_id)

        return raw_url

    def _file_attachment_text(self, file_attachment: dict[str, Any]) -> str:
        summary = file_attachment_summary(file_attachment)
        if not summary:
            return ""
        return (
            "The user attached a local file for this request.\n"
            f"{summary}\n"
            "Use the available file or workspace tools if you need to inspect it."
        )

    def _post_json(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self.settings.base_url.rstrip('/')}/chat/completions"
        http_request = request.Request(
            url=url,
            data=body,
            headers=self._request_headers(),
            method="POST",
        )

        try:
            with open_http_url(
                http_request,
                timeout_seconds=self.settings.timeout,
                allow_private=True,
                require_private=self.settings.require_private_network,
            ) as response:
                return json.loads(response.read().decode("utf-8"))
        except error.HTTPError as exc:
            logger.warning("LLM provider request failed with HTTP status %s", exc.code)
            raise RuntimeError(f"LLM provider request failed: status={exc.code}") from exc
        except error.URLError as exc:
            raise RuntimeError("LLM provider network error") from exc

    def _stream_text_chunks(self, payload: dict[str, Any]) -> Iterator[str]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        url = f"{self.settings.base_url.rstrip('/')}/chat/completions"
        http_request = request.Request(
            url=url,
            data=body,
            headers=self._request_headers(),
            method="POST",
        )

        try:
            with open_http_url(
                http_request,
                timeout_seconds=self.settings.timeout,
                allow_private=True,
                require_private=self.settings.require_private_network,
            ) as response:
                completed = False
                for raw_line in response:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line or not line.startswith("data:"):
                        continue

                    payload_text = line[5:].strip()
                    if not payload_text:
                        continue
                    if payload_text == "[DONE]":
                        completed = True
                        break

                    chunk_text, finished = self._parse_stream_event(payload_text)
                    completed = completed or finished
                    if chunk_text:
                        yield chunk_text
                if not completed:
                    raise RuntimeError(
                        "LLM provider stream ended before completion"
                    )
        except error.HTTPError as exc:
            logger.warning("LLM provider request failed with HTTP status %s", exc.code)
            raise RuntimeError(f"LLM provider request failed: status={exc.code}") from exc
        except error.URLError as exc:
            raise RuntimeError("LLM provider network error") from exc

    def _parse_response(self, data: dict[str, Any]) -> LLMResponse:
        choices = data.get("choices")
        if not choices:
            raise RuntimeError("LLM provider response is missing choices")

        choice = choices[0]
        message_data = choice.get("message", {})
        tool_calls: list[ToolCall] = []
        for item in message_data.get("tool_calls") or []:
            if not isinstance(item, dict):
                continue
            function_data = item.get("function", {})
            if not isinstance(function_data, dict):
                function_data = {}
            tool_calls.append(
                ToolCall(
                    id=item.get("id", ""),
                    name=function_data.get("name", ""),
                    arguments=function_data.get("arguments", ""),
                )
            )

        content = message_data.get("content") or ""
        content, tag_reasoning = _extract_thinking_tags_from_content(content)
        reasoning_content, reasoning_field = _extract_reasoning_content(message_data)
        if not reasoning_content:
            reasoning_content = tag_reasoning

        assistant_message = LLMMessage(
            role=message_data.get("role", "assistant"),
            content=normalize_message_content(content),
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            reasoning_field=reasoning_field,
        )

        return LLMResponse(
            message=assistant_message,
            model=data.get("model", self.settings.model),
            finish_reason=choice.get("finish_reason"),
            usage=LLMUsage.from_dict(data.get("usage")),
            tool_calls=tool_calls,
            raw_response=data,
        )

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            **self.settings.extra_headers,
        }
        if self.settings.api_key and self.settings.api_key != "EMPTY":
            headers["Authorization"] = f"Bearer {self.settings.api_key}"
        return headers

    def _ensure_configured(self) -> None:
        if self.settings.model.strip():
            return
        raise RuntimeError(
            "LLM provider is not configured. Configure an LLM model in "
            "/admin/models or set LLM_MODEL before sending a message."
        )

    def _parse_stream_chunk(self, payload_text: str) -> str:
        return self._parse_stream_event(payload_text)[0]

    def _parse_stream_event(self, payload_text: str) -> tuple[str, bool]:
        try:
            data = json.loads(payload_text)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                "LLM provider stream returned invalid JSON: "
                f"{_sanitize_provider_detail(payload_text)}"
            ) from exc

        error_payload = data.get("error")
        if isinstance(error_payload, dict):
            detail = error_payload.get("message") or payload_text
            raise RuntimeError(
                f"LLM provider stream error: {_sanitize_provider_detail(detail)}"
            )

        choices = data.get("choices")
        if not choices:
            return "", False

        finished = any(
            isinstance(item, dict) and item.get("finish_reason") is not None
            for item in choices
        )
        choice = choices[0]
        if choice.get("finish_reason") == "length":
            logger.warning(
                "LLM stream hit output limit for model '%s'",
                self.settings.model,
            )
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            return "", finished

        content = delta.get("content")
        if isinstance(content, str):
            return content, finished
        return "", finished


def _sanitize_provider_detail(value: object) -> str:
    sanitized = sanitize_for_persistence(
        str(value or ""),
        max_string_bytes=2048,
        preserve_secret_references=False,
    )
    return sanitized if isinstance(sanitized, str) else "[REDACTED]"


def _merge_system_messages(messages: list[LLMMessage]) -> list[LLMMessage]:
    """Merge consecutive leading system messages into one.

    Some backends (e.g. vLLM) reject requests that contain more than one
    system message or a system message that is not at position 0.
    """
    if not messages:
        return messages

    system_parts: list[str] = []
    rest_start = 0
    for i, msg in enumerate(messages):
        if msg.role == "system":
            system_parts.append(message_content_to_text(msg.content))
            rest_start = i + 1
        else:
            break

    if len(system_parts) <= 1:
        return messages

    merged = LLMMessage(role="system", content="\n\n".join(system_parts))
    return [merged, *messages[rest_start:]]


def _extract_reasoning_content(data: dict[str, Any]) -> tuple[str, str]:
    for field_name in _REASONING_RESPONSE_FIELDS:
        value = data.get(field_name)
        if value:
            return str(value), field_name
    return "", "reasoning_content"


def _extract_thinking_tags_from_content(content: Any) -> tuple[Any, str]:
    if isinstance(content, str):
        matches = _THINKING_TAG_PATTERN.findall(content)
        if not matches:
            if "</think>" in content:
                return re.sub(r"</think>\s*$", "", content).strip(), ""
            return content, ""

        reasoning_content = "\n".join(match.strip() for match in matches if match.strip())
        cleaned_content = _THINKING_TAG_PATTERN.sub("", content)
        cleaned_content = re.sub(r"</think>\s*$", "", cleaned_content).strip()
        return cleaned_content, reasoning_content

    if not isinstance(content, list):
        return content, ""

    cleaned_blocks: list[Any] = []
    reasoning_parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            cleaned_blocks.append(block)
            continue

        block_type = str(block.get("type", "")).strip()
        if block_type == "think":
            think = str(block.get("think", "")).strip()
            if think:
                reasoning_parts.append(think)
            continue
        if block_type == "reasoning":
            reasoning = str(block.get("reasoning") or block.get("text") or "").strip()
            if reasoning:
                reasoning_parts.append(reasoning)
            continue

        cleaned_blocks.append(block)

    return cleaned_blocks, "\n".join(reasoning_parts)


def _get_required_env(source: Mapping[str, str], name: str) -> str:
    value = _get_optional_env(source, name)
    if value is None:
        raise ValueError(f"Missing required environment variable: {name}")

    return value


def _get_optional_env(
    source: Mapping[str, str],
    name: str,
    default: str | None = None,
) -> str | None:
    value = source.get(name)
    if value is None:
        return default

    cleaned = value.strip()
    if not cleaned:
        return default

    return cleaned
