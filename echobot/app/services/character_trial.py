"""Explicit, stateless character-preview inference for an admin-only local model."""
from __future__ import annotations

import asyncio
import os
from collections.abc import Callable

from ...models import LLMMessage, message_content_to_text
from ...network.http import validate_http_url
from ...providers.local_models import allowed_models, check_endpoint, local_endpoint
from ...providers.openai_compatible import OpenAICompatibleProvider, OpenAICompatibleSettings

_TIMEOUT_SECONDS = 20
_MAX_REPLY_CHARACTERS = 2048


class CharacterTrialDenied(ValueError):
    """The isolated trial is not explicitly enabled for this model."""


class CharacterTrialService:
    provider_factory: Callable[[OpenAICompatibleSettings], OpenAICompatibleProvider] = OpenAICompatibleProvider

    async def run(self, *, prompt: str, message: str, model: str) -> dict[str, str]:
        endpoint = local_endpoint()
        requested_model = str(model or "")
        if (
            not endpoint
            or requested_model != requested_model.strip()
            or requested_model not in allowed_models()
        ):
            raise CharacterTrialDenied("Character trial is not enabled")
        try:
            check_endpoint(endpoint)
            validate_http_url(
                endpoint,
                field_name="local model endpoint",
                allow_private=True,
                require_private=True,
            )
        except ValueError as exc:
            raise CharacterTrialDenied("Character trial is not enabled") from exc

        provider = self.provider_factory(
            OpenAICompatibleSettings(
                api_key=os.environ.get("ECHOBOT_LOCAL_MODELS_API_KEY", "").strip() or "EMPTY",
                model=requested_model,
                base_url=endpoint,
                timeout=_TIMEOUT_SECONDS,
                require_private_network=True,
                allow_local_fallback=False,
            )
        )
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS):
                result = await provider.generate(
                    [
                        LLMMessage(role="system", content=prompt),
                        LLMMessage(role="user", content=message),
                    ],
                    tools=None,
                    tool_choice=None,
                    temperature=0,
                    max_tokens=128,
                )
        except (asyncio.TimeoutError, OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError("Character trial failed") from exc
        reply = message_content_to_text(result.message.content).strip()
        if not reply or len(reply) > _MAX_REPLY_CHARACTERS:
            raise RuntimeError("Character trial failed")
        return {"reply": reply, "model": requested_model}


__all__ = ["CharacterTrialDenied", "CharacterTrialService"]
