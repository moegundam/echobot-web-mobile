"""Offline request-path regressions for model invocation latency."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from echobot.models import LLMMessage
from echobot.providers.openai_compatible import (
    OpenAICompatibleProvider,
    OpenAICompatibleSettings,
)


class ModelPayloadFastPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = OpenAICompatibleProvider(
            OpenAICompatibleSettings(
                api_key="test-key",
                model="test-model",
                base_url="https://example.invalid/v1",
            )
        )

    def test_text_only_payload_skips_thread_handoff(self) -> None:
        async def build() -> dict[str, object]:
            with patch(
                "echobot.providers.openai_compatible.asyncio.to_thread",
                new=AsyncMock(side_effect=AssertionError("unexpected thread handoff")),
            ):
                return await self.provider._build_payload_for_request(
                    messages=[
                        LLMMessage(role="system", content="Be concise."),
                        LLMMessage(role="user", content="Hello"),
                    ],
                    tools=None,
                    tool_choice=None,
                    temperature=0.2,
                    max_tokens=64,
                )

        payload = asyncio.run(build())

        self.assertEqual("test-model", payload["model"])
        self.assertEqual("Hello", payload["messages"][1]["content"])

    def test_structured_payload_keeps_attachment_safe_thread_handoff(self) -> None:
        async def build() -> tuple[dict[str, object], AsyncMock]:
            handoff = AsyncMock(side_effect=lambda func, **kwargs: func(**kwargs))
            with patch(
                "echobot.providers.openai_compatible.asyncio.to_thread",
                new=handoff,
            ):
                payload = await self.provider._build_payload_for_request(
                    messages=[
                        LLMMessage(
                            role="user",
                            content=[{"type": "text", "text": "Hello"}],
                        )
                    ],
                    tools=None,
                    tool_choice=None,
                    temperature=None,
                    max_tokens=None,
                )
            return payload, handoff

        payload, handoff = asyncio.run(build())

        handoff.assert_awaited_once()
        self.assertEqual("Hello", payload["messages"][0]["content"][0]["text"])


    def test_each_stream_event_decoded_once_including_secondary_finish(self):
        import json
        from contextlib import nullcontext

        events = [
            b'data: {"choices":[{"delta":{"content":"one"}}]}',
            b'data: {"choices":[{"delta":{"content":"two"}},{"finish_reason":"stop"}]}',
            b'data: {"choices":[],"usage":{"total_tokens":2}}',
        ]
        with patch("echobot.providers.openai_compatible.open_http_url", return_value=nullcontext(events)), \
                patch("echobot.providers.openai_compatible.json.loads", wraps=json.loads) as decode:
            self.assertEqual(list(self.provider._stream_text_chunks({"stream": True})), ["one", "two"])
        self.assertEqual(decode.call_count, len(events))

    def test_large_text_payload_stays_off_the_event_loop(self):
        handoff = AsyncMock(side_effect=lambda func, **kwargs: func(**kwargs))
        with patch("echobot.providers.openai_compatible.asyncio.to_thread", new=handoff):
            payload = asyncio.run(self.provider._build_payload_for_request(
                messages=[LLMMessage(role="user", content="x" * 4097)],
                tools=None, tool_choice=None, temperature=None, max_tokens=None,
            ))
        handoff.assert_awaited_once()
        self.assertEqual(len(payload["messages"][0]["content"]), 4097)


def test_stream_burst_wakes_loop_once_without_dropping_chunks(monkeypatch):
    import threading

    async def run():
        provider = OpenAICompatibleProvider(OpenAICompatibleSettings("", "test", "https://example.invalid/v1"))
        loop = asyncio.get_running_loop()
        schedule = loop.call_soon_threadsafe
        calls = []
        burst_complete = threading.Event()

        def track(callback, *args, **kwargs):
            if threading.current_thread().name == "echobot-openai-stream":
                calls.append(callback)
            return schedule(callback, *args, **kwargs)

        def burst(_payload):
            yield from ("a", "b", "c", "d")
            burst_complete.set()

        monkeypatch.setattr(loop, "call_soon_threadsafe", track)
        monkeypatch.setattr(provider, "_stream_text_chunks", burst)
        stream = provider.stream_generate([LLMMessage(role="user", content="hello")])
        task = asyncio.create_task(anext(stream))
        # Let the worker fill one burst before the event loop drains its callbacks.
        await asyncio.sleep(0)
        assert burst_complete.wait(timeout=2)
        chunks = [await task, *[item async for item in stream]]
        assert chunks == ["a", "b", "c", "d"]
        assert len(calls) <= 2  # A separate completion wakeup is allowed.

    asyncio.run(run())
