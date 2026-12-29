"""A stalled HTTP client must not accumulate a whole response or strand a producer."""
import asyncio
from types import SimpleNamespace

from echobot.app.auth import AccessRole
from echobot.app.routers.chat import run_chat_stream
from echobot.app.schemas import ChatRequest


def test_disconnect_while_full_stops_producer_and_propagates_backpressure():
    async def exercise():
        sent = 0
        finished = asyncio.Event()

        async def produce(*args, on_chunk, **kwargs):
            nonlocal sent
            try:
                while sent < 4096:
                    await on_chunk("one token")
                    sent += 1
                await asyncio.Event().wait()
            finally:
                finished.set()

        runtime = SimpleNamespace(
            context=SimpleNamespace(attachment_store=None, supports_image_input=False,
                                    tool_workspace=None, workspace=None, owner_user_id="test"),
            chat_service=SimpleNamespace(run_prompt_stream=produce),
        )
        response = await run_chat_stream(
            ChatRequest(prompt="synthetic", route_mode="chat_only"), runtime=runtime,
            access_role=AccessRole.ADMIN,
        )
        iterator = response.body_iterator
        await asyncio.wait_for(anext(iterator), timeout=1)
        await asyncio.sleep(0)
        await asyncio.wait_for(iterator.aclose(), timeout=1)
        assert finished.is_set()
        assert 1 <= sent <= 33

    asyncio.run(exercise())


def test_blocked_provider_thread_stops_when_consumer_disconnects(monkeypatch):
    import threading
    from echobot.providers.openai_compatible import OpenAICompatibleProvider, OpenAICompatibleSettings
    from echobot.models import LLMMessage

    producer_done = threading.Event()
    chunks = []

    def infinite(self, payload):
        try:
            for i in range(4000):
                chunks.append(i)
                yield "text"
        finally:
            producer_done.set()

    monkeypatch.setattr(OpenAICompatibleProvider, "_stream_text_chunks", infinite)

    async def exercise():
        provider = OpenAICompatibleProvider(OpenAICompatibleSettings("", "test-model", "http://127.0.0.1:9876/v1"))
        stream = provider.stream_generate([LLMMessage(role="user", content="fixture")])
        assert await asyncio.wait_for(anext(stream), timeout=1)
        await asyncio.sleep(0.06)
        await stream.aclose()
        assert await asyncio.to_thread(producer_done.wait, 1)
        assert len(chunks) <= 34

    asyncio.run(exercise())
