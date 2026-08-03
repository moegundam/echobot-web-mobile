from __future__ import annotations

import asyncio

import pytest

from echobot.memory import ReMeLightSettings, ReMeLightSupport
from echobot.models import LLMMessage


class _FakeReMeLight:
    instances: list["_FakeReMeLight"] = []

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.closed = False
        type(self).instances.append(self)

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def compact_tool_result(self, messages, **kwargs):
        del kwargs
        return list(messages)

    async def pre_reasoning_hook(self, **kwargs):
        return [], "delegate summary"


class _BlockingCloseReMeLight(_FakeReMeLight):
    close_started = asyncio.Event()
    allow_close = asyncio.Event()

    async def close(self) -> None:
        type(self).close_started.set()
        await type(self).allow_close.wait()
        self.closed = True


def test_abort_permanently_disables_reme_delegate(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("echobot.memory.support.ReMeLight", _FakeReMeLight)
    _FakeReMeLight.instances.clear()
    support = ReMeLightSupport(
        ReMeLightSettings(
            working_dir=tmp_path / "reme",
            llm_api_key="test-key",
            llm_base_url="https://example.invalid/v1",
            llm_model="test-model",
        )
    )

    async def scenario() -> None:
        await support.ensure_started()
        await support.abort()
        with pytest.raises(RuntimeError, match="disabled"):
            await support.ensure_started()

    asyncio.run(scenario())

    assert len(_FakeReMeLight.instances) == 1
    assert _FakeReMeLight.instances[0].closed


def test_reme_compaction_preserves_original_messages(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("echobot.memory.support.ReMeLight", _FakeReMeLight)
    support = ReMeLightSupport(
        ReMeLightSettings(
            working_dir=tmp_path / "reme",
            llm_api_key="test-key",
            llm_base_url="https://example.invalid/v1",
            llm_model="test-model",
        )
    )
    messages = [LLMMessage(role="user", content="original transcript")]

    prepared = asyncio.run(
        support.compact_history(
            messages,
            system_prompt="system",
            compressed_summary="local summary",
        )
    )

    assert prepared.messages == messages
    assert prepared.messages is not messages
    assert prepared.compressed_summary == "delegate summary"


def test_reme_startup_failure_closes_unpublished_delegate(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("echobot.memory.support.ReMeLight", _FakeReMeLight)
    _FakeReMeLight.instances.clear()
    support = ReMeLightSupport(
        ReMeLightSettings(
            working_dir=tmp_path / "reme",
            llm_api_key="test-key",
            llm_base_url="https://example.invalid/v1",
            llm_model="test-model",
        )
    )

    def fail_memory_setup() -> None:
        raise OSError("memory setup failed")

    monkeypatch.setattr(support, "_ensure_memory_files", fail_memory_setup)

    async def scenario() -> None:
        with pytest.raises(OSError, match="memory setup failed"):
            await support.ensure_started()

    asyncio.run(scenario())

    assert len(_FakeReMeLight.instances) == 1
    assert _FakeReMeLight.instances[0].closed
    assert support._reme is None


def test_reme_setup_cancellation_closes_unpublished_delegate(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("echobot.memory.support.ReMeLight", _FakeReMeLight)
    _FakeReMeLight.instances.clear()
    support = ReMeLightSupport(
        ReMeLightSettings(
            working_dir=tmp_path / "reme",
            llm_api_key="test-key",
            llm_base_url="https://example.invalid/v1",
            llm_model="test-model",
        )
    )

    async def scenario() -> None:
        setup_started = asyncio.Event()
        never_finish = asyncio.Event()

        async def suspend_memory_setup(*args, **kwargs) -> None:
            del args, kwargs
            setup_started.set()
            await never_finish.wait()

        monkeypatch.setattr(
            "echobot.memory.support.asyncio.to_thread", suspend_memory_setup
        )
        startup_task = asyncio.create_task(support.ensure_started())
        await setup_started.wait()
        startup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await startup_task

    asyncio.run(scenario())

    assert len(_FakeReMeLight.instances) == 1
    assert _FakeReMeLight.instances[0].closed
    assert support._reme is None


def test_reme_cleanup_cancellation_waits_for_unpublished_delegate_close(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr(
        "echobot.memory.support.ReMeLight", _BlockingCloseReMeLight
    )
    _BlockingCloseReMeLight.instances.clear()
    _BlockingCloseReMeLight.close_started = asyncio.Event()
    _BlockingCloseReMeLight.allow_close = asyncio.Event()
    support = ReMeLightSupport(
        ReMeLightSettings(
            working_dir=tmp_path / "reme",
            llm_api_key="test-key",
            llm_base_url="https://example.invalid/v1",
            llm_model="test-model",
        )
    )

    def fail_memory_setup() -> None:
        raise OSError("memory setup failed")

    monkeypatch.setattr(support, "_ensure_memory_files", fail_memory_setup)

    async def scenario() -> None:
        startup_task = asyncio.create_task(support.ensure_started())
        await _BlockingCloseReMeLight.close_started.wait()
        startup_task.cancel()
        await asyncio.sleep(0)
        assert not startup_task.done()
        assert support._reme is None

        _BlockingCloseReMeLight.allow_close.set()
        with pytest.raises(asyncio.CancelledError):
            await startup_task

    asyncio.run(scenario())

    assert len(_BlockingCloseReMeLight.instances) == 1
    assert _BlockingCloseReMeLight.instances[0].closed
    assert support._reme is None
