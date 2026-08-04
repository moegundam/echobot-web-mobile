from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from echobot.app.services.session_turn_runtime import resolve_session_turn_runtime
from echobot.providers import OpenAICompatibleProvider
from echobot.session_policy import SessionExecutionPolicy


class SessionTurnRuntimePolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_privacy_mode_binds_all_openai_providers_to_private_network(self) -> None:
        context = SimpleNamespace(
            attachment_store=None,
            default_temperature=None,
            default_max_tokens=None,
            dedicated_decision_provider=True,
            dedicated_roleplay_provider=True,
            decision_provider=_provider("decision"),
            roleplay_provider=_provider("roleplay"),
        )
        runtime = SimpleNamespace(context=context)

        with (
            patch(
                "echobot.app.services.session_turn_runtime._session_override",
                new=AsyncMock(return_value={"privacy_mode": True}),
            ),
            patch(
                "echobot.app.services.session_turn_runtime.resolve_session_execution_policy",
                new=AsyncMock(
                    return_value=(
                        "private-session",
                        SessionExecutionPolicy(privacy_mode=True),
                    ),
                ),
            ),
            patch(
                "echobot.app.services.session_turn_runtime.runtime_bindings_for_role",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "echobot.app.services.session_turn_runtime.model_profile_id_for_role",
                new=AsyncMock(return_value="local"),
            ),
            patch(
                "echobot.app.services.session_turn_runtime._resolve_llm_profile",
                new=AsyncMock(
                    return_value={
                        "chat": {
                            "model": "agent",
                            "base_url": "http://10.0.0.2:4000/v1",
                            "api_key": "EMPTY",
                        }
                    }
                ),
            ),
        ):
            turn_runtime = await resolve_session_turn_runtime(
                runtime,
                "private-session",
                "default",
            )

        self.assertTrue(turn_runtime.policy.privacy_mode)
        for provider in (
            turn_runtime.agent_provider,
            turn_runtime.decision_provider,
            turn_runtime.roleplay_provider,
        ):
            self.assertIsInstance(provider, OpenAICompatibleProvider)
            assert isinstance(provider, OpenAICompatibleProvider)
            self.assertTrue(provider.settings.require_private_network)


def _provider(model: str) -> OpenAICompatibleProvider:
    from echobot.providers import OpenAICompatibleSettings

    return OpenAICompatibleProvider(
        OpenAICompatibleSettings(
            api_key="EMPTY",
            model=model,
            base_url="http://10.0.0.2:4000/v1",
        )
    )


if __name__ == "__main__":
    unittest.main()
