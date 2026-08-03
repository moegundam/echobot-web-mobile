from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..providers.base import LLMProvider, PrivateNetworkEnforceableProvider
from ..runtime.session_policy import SessionExecutionPolicy


@dataclass(frozen=True, slots=True)
class ConversationTurnRuntime:
    agent_provider: LLMProvider | None = None
    decision_provider: LLMProvider | None = None
    roleplay_provider: LLMProvider | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    policy: SessionExecutionPolicy = field(default_factory=SessionExecutionPolicy)


TurnRuntimeResolver = Callable[
    [str, str],
    Awaitable[ConversationTurnRuntime],
]


def apply_session_policy(
    runtime: ConversationTurnRuntime,
    minimum_policy: SessionExecutionPolicy,
) -> ConversationTurnRuntime:
    """Apply the strictest current/durable policy to every turn provider."""
    policy = runtime.policy.strictest(minimum_policy)
    return ConversationTurnRuntime(
        agent_provider=_provider_for_policy(runtime.agent_provider, policy),
        decision_provider=_provider_for_policy(runtime.decision_provider, policy),
        roleplay_provider=_provider_for_policy(runtime.roleplay_provider, policy),
        temperature=runtime.temperature,
        max_tokens=runtime.max_tokens,
        policy=policy,
    )


def _provider_for_policy(
    provider: LLMProvider | None,
    policy: SessionExecutionPolicy,
) -> LLMProvider | None:
    if provider is None or not policy.privacy_mode:
        return provider
    if not isinstance(provider, PrivateNetworkEnforceableProvider):
        raise RuntimeError(
            "Privacy Mode requires an LLM provider with private-network enforcement"
        )
    bound_provider = provider.for_private_network_only()
    if (
        not isinstance(bound_provider, PrivateNetworkEnforceableProvider)
        or not bound_provider.private_network_enforced
    ):
        raise RuntimeError(
            "Privacy Mode provider did not confirm private-network enforcement"
        )
    return bound_provider


__all__ = [
    "ConversationTurnRuntime",
    "TurnRuntimeResolver",
    "apply_session_policy",
]
