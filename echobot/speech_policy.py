from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from .session_policy import SessionExecutionPolicy


class LocalSpeechProvider:
    """Explicit capability marker for trusted in-process speech providers."""


class PrivateNetworkEnforceableSpeechProvider(ABC):
    """Network speech provider that can enforce private-only connections."""

    @property
    @abstractmethod
    def private_network_enforced(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def for_private_network_only(self) -> Any:
        raise NotImplementedError


_CURRENT_SPEECH_POLICY: ContextVar[SessionExecutionPolicy] = ContextVar(
    "echobot_speech_policy",
    default=SessionExecutionPolicy(),
)


@contextmanager
def bind_speech_execution_policy(
    policy: SessionExecutionPolicy | None,
) -> Iterator[None]:
    token = _CURRENT_SPEECH_POLICY.set(policy or SessionExecutionPolicy())
    try:
        yield
    finally:
        _CURRENT_SPEECH_POLICY.reset(token)


def speech_model_download_allowed() -> bool:
    return not _CURRENT_SPEECH_POLICY.get().privacy_mode


def speech_provider_for_policy(
    provider: Any,
    policy: SessionExecutionPolicy | None,
    *,
    kind: str,
) -> Any:
    """Return a provider that satisfies the Session speech boundary."""
    effective_policy = policy or SessionExecutionPolicy()
    if not effective_policy.privacy_mode:
        return provider

    if isinstance(provider, LocalSpeechProvider):
        return provider

    if not isinstance(provider, PrivateNetworkEnforceableSpeechProvider):
        raise RuntimeError(
            f"Privacy Mode requires a local or private-network-enforced {kind} provider",
        )

    bound_provider = provider.for_private_network_only()
    if (
        not isinstance(bound_provider, PrivateNetworkEnforceableSpeechProvider)
        or bound_provider.private_network_enforced is not True
    ):
        raise RuntimeError(
            f"Privacy Mode {kind} provider did not confirm private-network enforcement",
        )
    return bound_provider


__all__ = [
    "LocalSpeechProvider",
    "PrivateNetworkEnforceableSpeechProvider",
    "bind_speech_execution_policy",
    "speech_model_download_allowed",
    "speech_provider_for_policy",
]
