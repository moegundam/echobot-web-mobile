from __future__ import annotations

import re
from typing import Protocol

from .base import (
    DEFAULT_MAX_SECRET_BYTES,
    SecretMetadata,
    SecretStoreError,
    SecretValue,
    validate_secret_value,
    validate_size_limit,
)
from .reference import validate_keyring_secret_name


_KEYRING_SCOPE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class KeyringBackend(Protocol):
    def get_password(self, service: str, username: str) -> str | None: ...

    def set_password(self, service: str, username: str, password: str) -> None: ...

    def delete_password(self, service: str, username: str) -> None: ...


class OSKeyringSecretStore:
    """Use the active operating-system keyring with an owner namespace."""

    def __init__(
        self,
        *,
        service_name: str = "EchoBot",
        namespace: str = "local",
        backend: KeyringBackend | None = None,
        max_secret_bytes: int = DEFAULT_MAX_SECRET_BYTES,
    ) -> None:
        self._service_name = _validate_scope(service_name, field_name="service")
        self._namespace = _validate_scope(namespace, field_name="namespace")
        self._backend_override = backend
        self._max_secret_bytes = validate_size_limit(
            max_secret_bytes,
            setting_name="max_secret_bytes",
        )

    def get(self, name: str) -> SecretValue | None:
        account = self._account(name)
        available, value = self._backend_call(
            "get_password",
            self._service_name,
            account,
        )
        if not available:
            raise SecretStoreError("OS keyring is unavailable")
        if value is None:
            return None
        validated = validate_secret_value(
            value,
            max_bytes=self._max_secret_bytes,
        )
        return SecretValue(
            value=validated,
            metadata=SecretMetadata(configured=True, source="os_keyring"),
        )

    def metadata(self, name: str) -> SecretMetadata:
        secret = self.get(name)
        return secret.metadata if secret else SecretMetadata(configured=False)

    def set(self, name: str, value: str) -> SecretMetadata:
        account = self._account(name)
        validated = validate_secret_value(
            value,
            max_bytes=self._max_secret_bytes,
        )
        available, _ = self._backend_call(
            "set_password",
            self._service_name,
            account,
            validated,
        )
        if not available:
            raise SecretStoreError("OS keyring is unavailable")
        return SecretMetadata(configured=True, source="os_keyring")

    def delete(self, name: str) -> SecretMetadata:
        account = self._account(name)
        available, existing = self._backend_call(
            "get_password",
            self._service_name,
            account,
        )
        if not available:
            raise SecretStoreError("OS keyring is unavailable")
        if existing is None:
            return SecretMetadata(configured=False)
        available, _ = self._backend_call(
            "delete_password",
            self._service_name,
            account,
        )
        if not available:
            raise SecretStoreError("OS keyring is unavailable")
        return SecretMetadata(configured=False)

    def _account(self, name: str) -> str:
        return f"{self._namespace}/{validate_keyring_secret_name(name)}"

    def _backend_call(self, method_name: str, *args):
        try:
            backend = self._backend_override or _load_keyring_backend()
            method = getattr(backend, method_name)
            return True, method(*args)
        except Exception:
            pass
        return False, None


def _load_keyring_backend() -> KeyringBackend:
    import keyring

    return keyring


def _validate_scope(value: object, *, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"OS keyring {field_name} must be text")
    cleaned = value.strip()
    if not _KEYRING_SCOPE_PATTERN.fullmatch(cleaned):
        raise ValueError(f"OS keyring {field_name} is invalid")
    return cleaned


__all__ = ["KeyringBackend", "OSKeyringSecretStore"]
