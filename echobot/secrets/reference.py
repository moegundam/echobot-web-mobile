from __future__ import annotations

import re
from dataclasses import dataclass

from .base import SecretConfigurationError


DEFAULT_SECRET_REF_SCHEME = "env"
MAX_SECRET_REF_LENGTH = 512
_ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KEYRING_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@-]{0,254}$")
_SUPPORTED_SCHEMES = frozenset({"env", "keyring"})


@dataclass(frozen=True, slots=True)
class SecretReference:
    scheme: str
    name: str
    legacy: bool = False

    @property
    def canonical(self) -> str:
        return f"{self.scheme}:{self.name}"


def parse_secret_reference(value: object) -> SecretReference:
    if not isinstance(value, str):
        raise SecretConfigurationError("Secret reference must be text")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_SECRET_REF_LENGTH or "\x00" in cleaned:
        raise SecretConfigurationError("Secret reference is invalid")

    legacy = ":" not in cleaned
    if legacy:
        scheme = DEFAULT_SECRET_REF_SCHEME
        name = cleaned
    else:
        raw_scheme, name = cleaned.split(":", 1)
        scheme = raw_scheme.lower()

    if scheme not in _SUPPORTED_SCHEMES:
        raise SecretConfigurationError("Secret reference source is unsupported")
    if scheme == "env":
        if not _ENV_NAME_PATTERN.fullmatch(name):
            raise SecretConfigurationError("Environment secret reference is invalid")
    else:
        name = validate_keyring_secret_name(name)
    return SecretReference(scheme=scheme, name=name, legacy=legacy)


def normalize_secret_reference(value: object) -> str:
    reference = parse_secret_reference(value)
    return reference.name if reference.legacy else reference.canonical


def validate_keyring_secret_name(value: object) -> str:
    if not isinstance(value, str):
        raise SecretConfigurationError("OS keyring secret reference is invalid")
    if (
        not _KEYRING_NAME_PATTERN.fullmatch(value)
        or value.startswith("/")
        or value.endswith("/")
        or "//" in value
    ):
        raise SecretConfigurationError("OS keyring secret reference is invalid")
    return value


__all__ = [
    "DEFAULT_SECRET_REF_SCHEME",
    "MAX_SECRET_REF_LENGTH",
    "SecretReference",
    "normalize_secret_reference",
    "parse_secret_reference",
    "validate_keyring_secret_name",
]
