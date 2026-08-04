from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from echobot.security import (
    CYCLE_MARKER,
    DEPTH_LIMIT_MARKER,
    ITEM_LIMIT_MARKER,
    OBJECT_MARKER,
    REDACTED_TEXT,
    sanitize_for_persistence,
)


class ExplosiveRepr:
    def __repr__(self) -> str:
        raise AssertionError("repr should not be called")


def _join(*parts: str) -> str:
    return "".join(parts)


class SensitiveSanitizerTests(unittest.TestCase):
    def test_redacts_nested_secret_keys_and_preserves_metadata_suffixes(self) -> None:
        payload = {
            "apiKey": "openai-secret",
            "ACCESS-TOKEN": "access-secret",
            "nested": {
                "token": "inline-token",
                "clientSecret": "client-secret",
                "webhook-url": "https://secret.example/hook",
                "apiKeyConfigured": True,
                "apiKeyDigest": "sha256:abc123",
                "apiKeyRef": "vault://team/service",
                "note": "hello from the user",
            },
        }

        sanitized = sanitize_for_persistence(payload)
        serialized = json.dumps(sanitized, ensure_ascii=False)

        self.assertEqual(REDACTED_TEXT, sanitized["apiKey"])
        self.assertEqual(REDACTED_TEXT, sanitized["ACCESS-TOKEN"])
        self.assertEqual(REDACTED_TEXT, sanitized["nested"]["token"])
        self.assertEqual(REDACTED_TEXT, sanitized["nested"]["clientSecret"])
        self.assertEqual(REDACTED_TEXT, sanitized["nested"]["webhook-url"])
        self.assertTrue(sanitized["nested"]["apiKeyConfigured"])
        self.assertEqual("sha256:abc123", sanitized["nested"]["apiKeyDigest"])
        self.assertEqual("vault://team/service", sanitized["nested"]["apiKeyRef"])
        self.assertEqual("hello from the user", sanitized["nested"]["note"])
        self.assertNotIn("openai-secret", serialized)
        self.assertNotIn("access-secret", serialized)
        self.assertNotIn("client-secret", serialized)
        self.assertNotIn("secret.example", serialized)

    def test_can_redact_secret_references_at_api_visible_boundaries(self) -> None:
        sanitized = sanitize_for_persistence(
            {
                "secret_ref": "keyring:provider/main",
                "api_key_ref": "env:OPENAI_API_KEY",
                "api_key_digest": "sha256:abc123",
            },
            preserve_secret_references=False,
        )

        self.assertEqual(REDACTED_TEXT, sanitized["secret_ref"])
        self.assertEqual(REDACTED_TEXT, sanitized["api_key_ref"])
        self.assertEqual("sha256:abc123", sanitized["api_key_digest"])

    def test_redacts_direct_credential_values_and_collections(self) -> None:
        sanitized = sanitize_for_persistence(
            {
                "credential": "scalar-canary",
                "credentials": ["list-canary"],
            }
        )

        self.assertEqual(REDACTED_TEXT, sanitized["credential"])
        self.assertEqual(REDACTED_TEXT, sanitized["credentials"])

    def test_rejects_oversized_json_shaped_strings_before_parsing(self) -> None:
        oversized = '{"api_key":"' + ("x" * 10_000) + '"}'

        with patch("echobot.security.sanitizer.json.loads") as loads:
            sanitized = sanitize_for_persistence(oversized, max_string_bytes=64)

        self.assertEqual(REDACTED_TEXT, sanitized)
        loads.assert_not_called()

    def test_replaces_cycles_without_recursing_forever(self) -> None:
        payload: dict[str, object] = {}
        payload["self"] = payload
        payload["api_key"] = "cycle-secret"

        sanitized = sanitize_for_persistence(payload)

        self.assertEqual(CYCLE_MARKER, sanitized["self"])
        self.assertEqual(REDACTED_TEXT, sanitized["api_key"])

    def test_applies_depth_and_item_limits(self) -> None:
        nested = {"level1": {"level2": {"level3": {"password": "too-deep"}}}}
        limited_nested = sanitize_for_persistence(nested, max_depth=2)
        limited_list = sanitize_for_persistence(list(range(5)), max_items=3)

        self.assertEqual(DEPTH_LIMIT_MARKER, limited_nested["level1"]["level2"])
        self.assertEqual([0, 1, 2, ITEM_LIMIT_MARKER], limited_list)

    def test_bounds_long_strings_without_losing_the_prefix(self) -> None:
        text = "ordinary conversation " * 8

        sanitized = sanitize_for_persistence(text, max_string_bytes=24)

        self.assertTrue(sanitized.startswith("ordinary"))
        self.assertTrue(sanitized.endswith("TRUNCATED]"))
        self.assertLessEqual(len(sanitized.encode("utf-8")), 24)

    def test_redacts_inline_credentials_but_keeps_surrounding_text(self) -> None:
        openai_token = _join(
            "s",
            "k",
            "-",
            "proj-abcdefghijklmnopqrstuvwxyz1234567890",
        )
        github_token = _join(
            "g",
            "h",
            "p",
            "_",
            "abcdefghijklmnopqrstuvwxyz123456",
        )
        fine_grained_token = _join(
            "github",
            "_",
            "pat",
            "_",
            "abcdefghijklmnopqrstuvwxyz_1234567890",
        )
        aws_access_key = _join("A", "K", "I", "A", "1234567890ABCDEF")
        pem_block = "\n".join(
            [
                _join("-----BEGIN ", "PRIVATE KEY", "-----"),
                "abc123",
                _join("-----END ", "PRIVATE KEY", "-----"),
            ]
        )
        samples = [
            (
                "Authorization: Bearer bearer-secret-value",
                "bearer-secret-value",
            ),
            (
                "Authorization: Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ==",
                "QWxhZGRpbjpvcGVuIHNlc2FtZQ==",
            ),
            (
                f"OpenAI key {openai_token}",
                openai_token,
            ),
            (
                f"GitHub token {github_token}",
                github_token,
            ),
            (
                f"Fine-grained {fine_grained_token}",
                fine_grained_token,
            ),
            (
                "Telegram 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
                "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi",
            ),
            (
                f"AWS {aws_access_key} credential",
                aws_access_key,
            ),
            (
                pem_block,
                "abc123",
            ),
        ]

        for text, secret_fragment in samples:
            with self.subTest(text=text):
                sanitized = sanitize_for_persistence(text)
                self.assertNotIn(secret_fragment, sanitized)
                self.assertIn(REDACTED_TEXT, sanitized)

    def test_preserves_ordinary_prose_without_credential_patterns(self) -> None:
        text = (
            "Please keep this secret between us. The token budget is low, "
            "and the password prompt never appeared."
        )

        sanitized = sanitize_for_persistence(text)

        self.assertEqual(text, sanitized)

    def test_redacts_inline_secret_assignments_and_url_query_values(self) -> None:
        samples = (
            ("api_key=assignment-canary", "assignment-canary"),
            ("password: 'quoted-canary'", "quoted-canary"),
            (
                "password=\"multiline\nquoted-canary\"",
                "multiline\nquoted-canary",
            ),
            (
                r'password="abc\"def"',
                r'abc\"def',
            ),
            (
                'api_key="unterminated-secret',
                "unterminated-secret",
            ),
            (
                "https://alice:basic-auth-canary@example.invalid/callback",
                "basic-auth-canary",
            ),
            (
                "https://alice:p%40ss%3Aword@auth.example.invalid/callback",
                "p%40ss%3Aword",
            ),
            (
                "https://alice%3Ap%40ssword@auth.example.invalid/callback",
                "p%40ssword",
            ),
            (
                "https://alice:raw@at@auth.example.invalid/callback",
                "raw@at",
            ),
            (
                "redis://:password-only-canary@cache.example.invalid/0",
                "password-only-canary",
            ),
            (
                "redis://%3Aencoded-password-only-canary@cache.example.invalid/0",
                "encoded-password-only-canary",
            ),
            (
                "https://example.invalid/callback?token=query-canary&mode=test",
                "query-canary",
            ),
            ('{"client_secret":"json-canary","safe":"visible"}', "json-canary"),
        )

        for text, secret_fragment in samples:
            with self.subTest(text=text):
                sanitized = sanitize_for_persistence(text)
                self.assertNotIn(secret_fragment, sanitized)
                self.assertIn(REDACTED_TEXT, sanitized)

    def test_scanner_preserves_safe_boundaries_while_redacting_values(self) -> None:
        self.assertEqual(
            'password="[REDACTED]" trailing text',
            sanitize_for_persistence(r'password="abc\"def" trailing text'),
        )
        self.assertEqual(
            'api_key="[REDACTED]',
            sanitize_for_persistence('api_key="unterminated-secret'),
        )
        self.assertEqual(
            "https://alice:[REDACTED]@auth.example.invalid/callback",
            sanitize_for_persistence(
                "https://alice:raw@at@auth.example.invalid/callback"
            ),
        )
        self.assertEqual(
            "https://alice:[REDACTED]@auth.example.invalid/callback",
            sanitize_for_persistence(
                "https://alice:p%40ss%3Aword@auth.example.invalid/callback"
            ),
        )
        self.assertEqual(
            "https://alice%3A[REDACTED]@auth.example.invalid/callback",
            sanitize_for_persistence(
                "https://alice%3Ap%40ssword@auth.example.invalid/callback"
            ),
        )
        self.assertEqual(
            "redis://:[REDACTED]@cache.example.invalid/0",
            sanitize_for_persistence(
                "redis://:password-only-canary@cache.example.invalid/0"
            ),
        )
        self.assertEqual(
            "redis://%3A[REDACTED]@cache.example.invalid/0",
            sanitize_for_persistence(
                "redis://%3Aencoded-password-only-canary@cache.example.invalid/0"
            ),
        )

    def test_avoids_repr_for_arbitrary_objects(self) -> None:
        payload = {"error": ExplosiveRepr()}

        sanitized = sanitize_for_persistence(payload)

        self.assertEqual(OBJECT_MARKER, sanitized["error"])
