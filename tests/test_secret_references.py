from __future__ import annotations

import unittest
from unittest.mock import patch

from echobot.secrets import (
    CompositeSecretStore,
    OSKeyringSecretStore,
    SecretConfigurationError,
    SecretMetadata,
    SecretStoreError,
    SecretValue,
    build_runtime_secret_store,
    normalize_secret_reference,
    parse_secret_reference,
)


class _FakeSecretStore:
    def __init__(self, source: str, values: dict[str, str] | None = None) -> None:
        self.source = source
        self.values = dict(values or {})
        self.lookups: list[str] = []

    def get(self, name: str) -> SecretValue | None:
        self.lookups.append(name)
        value = self.values.get(name)
        if value is None:
            return None
        return SecretValue(
            value=value,
            metadata=SecretMetadata(configured=True, source=self.source),
        )

    def metadata(self, name: str) -> SecretMetadata:
        resolved = self.get(name)
        return resolved.metadata if resolved else SecretMetadata(configured=False)


class _FakeKeyringBackend:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.error: Exception | None = None

    def get_password(self, service: str, username: str) -> str | None:
        self.calls.append(("get", service, username))
        if self.error is not None:
            raise self.error
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.calls.append(("set", service, username))
        if self.error is not None:
            raise self.error
        self.values[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.calls.append(("delete", service, username))
        if self.error is not None:
            raise self.error
        self.values.pop((service, username), None)


class SecretReferenceTests(unittest.TestCase):
    def test_legacy_environment_name_and_explicit_env_ref_are_compatible(self) -> None:
        legacy = parse_secret_reference("ECHOBOT_MCP_TOKEN")
        explicit = parse_secret_reference("env:ECHOBOT_MCP_TOKEN")

        self.assertEqual((legacy.scheme, legacy.name), ("env", "ECHOBOT_MCP_TOKEN"))
        self.assertTrue(legacy.legacy)
        self.assertEqual((explicit.scheme, explicit.name), ("env", "ECHOBOT_MCP_TOKEN"))
        self.assertFalse(explicit.legacy)
        self.assertEqual(
            normalize_secret_reference("ECHOBOT_MCP_TOKEN"),
            "ECHOBOT_MCP_TOKEN",
        )
        self.assertEqual(
            normalize_secret_reference("ENV:ECHOBOT_MCP_TOKEN"),
            "env:ECHOBOT_MCP_TOKEN",
        )

    def test_keyring_ref_accepts_namespaced_account_without_exposing_a_value(self) -> None:
        reference = parse_secret_reference("keyring:provider/openai/main")

        self.assertEqual(reference.scheme, "keyring")
        self.assertEqual(reference.name, "provider/openai/main")
        self.assertEqual(reference.canonical, "keyring:provider/openai/main")

    def test_invalid_or_unsupported_refs_fail_closed(self) -> None:
        invalid = (
            "",
            "file:/tmp/token",
            "vault:secret/token",
            "env:NOT VALID",
            "keyring:/missing-prefix",
            "keyring:missing-suffix/",
            "keyring:bad//segment",
            "env:VALUE\x00EXTRA",
            "keyring:" + "x" * 512,
        )
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(SecretConfigurationError):
                    parse_secret_reference(value)


class CompositeSecretStoreTests(unittest.TestCase):
    def test_routes_legacy_and_explicit_refs_without_fallback(self) -> None:
        environment = _FakeSecretStore("environment", {"TOKEN": "env-secret"})
        keyring = _FakeSecretStore("os_keyring", {"provider/main": "key-secret"})
        store = CompositeSecretStore({"env": environment, "keyring": keyring})

        legacy = store.get("TOKEN")
        explicit = store.get("env:TOKEN")
        keyring_value = store.get("keyring:provider/main")

        self.assertEqual(legacy.value if legacy else None, "env-secret")
        self.assertEqual(explicit.value if explicit else None, "env-secret")
        self.assertEqual(keyring_value.value if keyring_value else None, "key-secret")
        self.assertEqual(environment.lookups, ["TOKEN", "TOKEN"])
        self.assertEqual(keyring.lookups, ["provider/main"])

    def test_missing_keyring_value_does_not_fall_back_to_environment(self) -> None:
        environment = _FakeSecretStore(
            "environment",
            {"provider/main": "must-not-be-used"},
        )
        keyring = _FakeSecretStore("os_keyring")
        store = CompositeSecretStore({"env": environment, "keyring": keyring})

        resolved = store.get("keyring:provider/main")

        self.assertIsNone(resolved)
        self.assertEqual(environment.lookups, [])

    def test_runtime_builder_wires_environment_and_namespaced_keyring(self) -> None:
        backend = _FakeKeyringBackend()
        backend.values[("EchoBotTest", "owner-1/provider/main")] = "key-secret"
        store = build_runtime_secret_store(
            owner_user_id="owner-1",
            environment={
                "ECHOBOT_KEYRING_SERVICE": "EchoBotTest",
                "MCP_TOKEN": "env-secret",
            },
            keyring_backend=backend,
        )

        environment_value = store.get("MCP_TOKEN")
        keyring_value = store.get("keyring:provider/main")

        self.assertEqual(environment_value.value if environment_value else None, "env-secret")
        self.assertEqual(keyring_value.value if keyring_value else None, "key-secret")
        self.assertIn(("get", "EchoBotTest", "owner-1/provider/main"), backend.calls)


class OSKeyringSecretStoreTests(unittest.TestCase):
    def test_set_get_metadata_and_delete_use_owner_namespace(self) -> None:
        backend = _FakeKeyringBackend()
        store = OSKeyringSecretStore(
            service_name="EchoBot",
            namespace="user-abc",
            backend=backend,
        )

        created = store.set("provider/main", "keyring-secret")
        resolved = store.get("provider/main")
        metadata = store.metadata("provider/main")
        deleted = store.delete("provider/main")

        self.assertTrue(created.configured)
        self.assertEqual(created.source, "os_keyring")
        self.assertIsNone(created.version)
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(resolved.value, "keyring-secret")
        self.assertNotIn("keyring-secret", repr(resolved))
        self.assertEqual(metadata.source, "os_keyring")
        self.assertFalse(deleted.configured)
        self.assertIsNone(store.get("provider/main"))
        self.assertIn(("set", "EchoBot", "user-abc/provider/main"), backend.calls)

    def test_backend_failure_is_sanitized_and_never_falls_back(self) -> None:
        backend = _FakeKeyringBackend()
        backend.error = RuntimeError("backend leaked keyring-secret")
        store = OSKeyringSecretStore(
            service_name="EchoBot",
            namespace="user-abc",
            backend=backend,
        )

        with self.assertRaises(SecretStoreError) as raised:
            store.get("provider/main")

        self.assertEqual(str(raised.exception), "OS keyring is unavailable")
        self.assertNotIn("keyring-secret", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertIsNone(raised.exception.__context__)

    def test_missing_key_is_unconfigured(self) -> None:
        store = OSKeyringSecretStore(
            service_name="EchoBot",
            namespace="user-abc",
            backend=_FakeKeyringBackend(),
        )

        self.assertIsNone(store.get("missing"))
        self.assertFalse(store.metadata("missing").configured)

    def test_direct_keyring_names_use_reference_validation(self) -> None:
        store = OSKeyringSecretStore(
            service_name="EchoBot",
            namespace="user-abc",
            backend=_FakeKeyringBackend(),
        )

        for name in ("/absolute", "trailing/", "double//segment", "bad value"):
            with self.subTest(name=name):
                with self.assertRaises(SecretConfigurationError):
                    store.get(name)

    def test_missing_keyring_module_fails_closed_without_import_details(self) -> None:
        store = OSKeyringSecretStore(
            service_name="EchoBot",
            namespace="user-abc",
        )

        with patch(
            "echobot.secrets.os_keyring._load_keyring_backend",
            side_effect=ImportError("missing module with secret-canary"),
        ):
            with self.assertRaises(SecretStoreError) as raised:
                store.get("provider/main")

        self.assertEqual(str(raised.exception), "OS keyring is unavailable")
        self.assertNotIn("secret-canary", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
