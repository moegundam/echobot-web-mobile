"""Provider-neutral secret-store contracts and local adapters."""

from .base import (
    DEFAULT_MAX_SECRET_BYTES,
    DEFAULT_MAX_STORE_BYTES,
    SecretConfigurationError,
    SecretMetadata,
    SecretPermissionError,
    SecretStore,
    SecretStoreError,
    SecretValue,
)
from .environment import EnvironmentSecretStore
from .composite import CompositeSecretStore
from .local_json import LocalJsonSecretStore
from .os_keyring import KeyringBackend, OSKeyringSecretStore
from .reference import (
    DEFAULT_SECRET_REF_SCHEME,
    MAX_SECRET_REF_LENGTH,
    SecretReference,
    normalize_secret_reference,
    parse_secret_reference,
    validate_keyring_secret_name,
)
from .runtime import DEFAULT_KEYRING_SERVICE, build_runtime_secret_store

__all__ = [
    "CompositeSecretStore",
    "DEFAULT_KEYRING_SERVICE",
    "DEFAULT_MAX_SECRET_BYTES",
    "DEFAULT_MAX_STORE_BYTES",
    "DEFAULT_SECRET_REF_SCHEME",
    "EnvironmentSecretStore",
    "KeyringBackend",
    "LocalJsonSecretStore",
    "MAX_SECRET_REF_LENGTH",
    "OSKeyringSecretStore",
    "SecretConfigurationError",
    "SecretMetadata",
    "SecretPermissionError",
    "SecretStore",
    "SecretStoreError",
    "SecretReference",
    "SecretValue",
    "build_runtime_secret_store",
    "normalize_secret_reference",
    "parse_secret_reference",
    "validate_keyring_secret_name",
]
