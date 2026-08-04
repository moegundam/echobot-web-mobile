from __future__ import annotations

from collections.abc import Mapping

from .base import SecretConfigurationError, SecretMetadata, SecretStore, SecretValue
from .reference import DEFAULT_SECRET_REF_SCHEME, parse_secret_reference


class CompositeSecretStore:
    """Route explicit secret references without cross-source fallback."""

    def __init__(
        self,
        stores: Mapping[str, SecretStore],
    ) -> None:
        normalized = {
            str(scheme).strip().lower(): store
            for scheme, store in stores.items()
            if str(scheme).strip()
        }
        if DEFAULT_SECRET_REF_SCHEME not in normalized:
            raise ValueError("Composite secret store default source is unavailable")
        self._stores = normalized

    def get(self, reference: str) -> SecretValue | None:
        parsed = parse_secret_reference(reference)
        return self._store_for(parsed.scheme).get(parsed.name)

    def metadata(self, reference: str) -> SecretMetadata:
        parsed = parse_secret_reference(reference)
        return self._store_for(parsed.scheme).metadata(parsed.name)

    def _store_for(self, scheme: str) -> SecretStore:
        store = self._stores.get(scheme)
        if store is None:
            raise SecretConfigurationError("Secret reference source is unavailable")
        return store


__all__ = ["CompositeSecretStore"]
