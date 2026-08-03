from __future__ import annotations

import os
from collections.abc import Mapping

from .composite import CompositeSecretStore
from .environment import EnvironmentSecretStore
from .os_keyring import KeyringBackend, OSKeyringSecretStore


DEFAULT_KEYRING_SERVICE = "EchoBot"


def build_runtime_secret_store(
    *,
    owner_user_id: str,
    environment: Mapping[str, str] | None = None,
    keyring_backend: KeyringBackend | None = None,
) -> CompositeSecretStore:
    source = os.environ if environment is None else environment
    service_name = str(
        source.get("ECHOBOT_KEYRING_SERVICE") or DEFAULT_KEYRING_SERVICE,
    ).strip()
    return CompositeSecretStore(
        {
            "env": EnvironmentSecretStore(source),
            "keyring": OSKeyringSecretStore(
                service_name=service_name,
                namespace=owner_user_id,
                backend=keyring_backend,
            ),
        }
    )


__all__ = ["DEFAULT_KEYRING_SERVICE", "build_runtime_secret_store"]
