from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..models import LLMMessage, is_message_content_empty
from .console import _configure_reme_internal_console_output
from .conversion import (
    _llm_messages_to_agentscope,
    _tool_response_to_text,
    _try_parse_json,
)
from .imports import Msg, ReMeLight
from .settings import MemoryPreparationResult, ReMeLightSettings


class ReMeLightSupport:
    def __init__(self, settings: ReMeLightSettings) -> None:
        if ReMeLight is None:
            raise RuntimeError("ReMeLight is unavailable in the current environment")

        self.settings = settings
        self._reme: ReMeLight | None = None
        self._state_lock = asyncio.Lock()
        self._disabled = False
        _configure_reme_internal_console_output(self.settings.console_output_enabled)

    @property
    def working_dir(self) -> Path:
        return self.settings.working_dir

    @classmethod
    def is_available(cls) -> bool:
        return ReMeLight is not None

    async def ensure_started(self) -> None:
        async with self._state_lock:
            if self._disabled:
                raise RuntimeError("ReMeLight support is disabled")
            if self._reme is not None:
                return

            reme = ReMeLight(
                working_dir=str(self.settings.working_dir),
                llm_api_key=self.settings.llm_api_key,
                llm_base_url=self.settings.llm_base_url,
                default_as_llm_config={
                    "backend": "openai",
                    "model_name": self.settings.llm_model,
                },
                default_file_store_config={
                    "fts_enabled": self.settings.fts_enabled,
                    "vector_enabled": self.settings.vector_enabled,
                },
                vector_weight=self.settings.vector_weight,
                candidate_multiplier=self.settings.candidate_multiplier,
            )
            try:
                await reme.start()
                await asyncio.to_thread(self._ensure_memory_files)
            except BaseException:
                # ``reme`` is intentionally not published until setup is complete.
                # Clean it up before propagating failure or cancellation so a started
                # delegate can never be left live but untracked.
                await self._close_unpublished_reme(reme)
                raise
            self._reme = reme

    @staticmethod
    async def _close_unpublished_reme(reme: ReMeLight) -> None:
        """Close a started but unpublished delegate without losing cleanup to cancellation."""
        close_task = asyncio.create_task(reme.close())
        cancellation_requested = False
        while not close_task.done():
            try:
                await asyncio.shield(close_task)
            except asyncio.CancelledError:
                cancellation_requested = True

        # Propagate a close failure for ordinary setup failures. A cancellation
        # remains cancellation after the delegate has been safely closed.
        close_task.result()
        if cancellation_requested:
            raise asyncio.CancelledError

    async def close(self) -> str:
        async with self._state_lock:
            reme = self._reme
            self._reme = None
        if reme is None:
            return ""

        summary_task_status = ""
        try:
            summary_task_status = await reme.await_summary_tasks()
        finally:
            await reme.close()

        return summary_task_status

    async def abort(self) -> None:
        """Permanently disable this delegate instance after a privacy transition."""
        async with self._state_lock:
            self._disabled = True
            reme = self._reme
            self._reme = None
        if reme is not None:
            await reme.close()

    async def compact_history(
        self,
        messages: list[LLMMessage],
        *,
        system_prompt: str,
        compressed_summary: str,
    ) -> MemoryPreparationResult:
        if not messages:
            return MemoryPreparationResult(
                messages=[],
                compressed_summary=compressed_summary,
            )

        await self.ensure_started()
        reme = self._require_reme()
        agent_messages = _llm_messages_to_agentscope(messages)
        await self._compact_tool_results(
            reme,
            agent_messages,
            keep_recent_messages=self.settings.tool_result_compact_keep_n,
        )
        _, next_summary = await reme.pre_reasoning_hook(
            messages=agent_messages,
            system_prompt=system_prompt,
            compressed_summary=compressed_summary,
            language=self.settings.language,
            max_input_length=self.settings.max_input_length,
            compact_ratio=self.settings.compact_ratio,
            memory_compact_reserve=self.settings.memory_compact_reserve,
            enable_tool_result_compact=False,
        )
        return MemoryPreparationResult(
            # SQLite review/audit remains the only durable message source. ReMe may
            # provide a best-effort summary, never a replacement transcript.
            messages=list(messages),
            compressed_summary=next_summary,
        )

    async def remember_turn(self, messages: list[LLMMessage]) -> None:
        turn_messages = [
            message
            for message in messages
            if not (message.role == "system" and is_message_content_empty(message.content))
        ]
        if not turn_messages:
            return

        await self.ensure_started()
        reme = self._require_reme()
        agent_messages = _llm_messages_to_agentscope(turn_messages)
        compacted_messages = await self._compact_tool_results(reme, agent_messages)
        reme.add_async_summary_task(
            messages=compacted_messages,
            language=self.settings.language,
            max_input_length=self.settings.max_input_length,
            compact_ratio=self.settings.compact_ratio,
        )

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        min_score: float = 0.1,
    ) -> dict[str, Any]:
        await self.ensure_started()
        reme = self._require_reme()
        response = await reme.memory_search(
            query=query,
            max_results=max_results,
            min_score=min_score,
        )
        text = _tool_response_to_text(response)
        parsed = _try_parse_json(text)
        if isinstance(parsed, list):
            return {
                "query": query,
                "results": parsed,
            }

        return {
            "query": query,
            "content": text,
        }

    @staticmethod
    def build_summary_message(compressed_summary: str) -> str:
        summary = compressed_summary.strip()
        if not summary:
            return ""

        return (
            "Compressed conversation summary from earlier turns. "
            "Use it as background context. Newer messages override it when they conflict.\n\n"
            f"{summary}"
        )

    def _ensure_memory_files(self) -> None:
        self.settings.working_dir.mkdir(parents=True, exist_ok=True)
        memory_file = self.settings.working_dir / "MEMORY.md"
        if not memory_file.exists():
            memory_file.write_text(
                "# MEMORY.md\n\n"
                "Use this file for durable user preferences, important decisions, and recurring setup notes.\n",
                encoding="utf-8",
            )

    async def _compact_tool_results(
        self,
        reme: ReMeLight,
        messages: list[Msg],
        *,
        keep_recent_messages: int = 0,
    ) -> list[Msg]:
        cutoff = len(messages) - max(keep_recent_messages, 0)
        if cutoff <= 0:
            return messages

        messages_to_compact = list(messages[:cutoff])
        compacted_messages = await reme.compact_tool_result(
            messages_to_compact,
            old_max_bytes=self.settings.tool_result_threshold,
            recent_max_bytes=self.settings.tool_result_threshold,
            retention_days=self.settings.retention_days,
            recent_n=0,
        )
        messages[:cutoff] = compacted_messages
        return messages

    def _require_reme(self) -> ReMeLight:
        if self._reme is None:
            raise RuntimeError("ReMeLight is not started")

        return self._reme
