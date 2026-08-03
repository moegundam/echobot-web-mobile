from __future__ import annotations

import unittest
from urllib.request import Request
from unittest.mock import MagicMock, patch

from echobot.network.http import (
    ValidatedRedirectHandler,
    _create_pinned_connection,
    validate_http_url,
)
from echobot.providers import OpenAICompatibleProvider, OpenAICompatibleSettings


class PrivateProviderPolicyTests(unittest.TestCase):
    def test_private_only_url_validation_rejects_public_targets(self) -> None:
        with self.assertRaisesRegex(ValueError, "private network"):
            validate_http_url(
                "https://8.8.8.8/v1",
                require_private=True,
            )

        self.assertEqual(
            "http://10.0.0.2:4000/v1",
            validate_http_url(
                "http://10.0.0.2:4000/v1",
                require_private=True,
            ),
        )

    def test_private_only_rejects_metadata_and_link_local_targets(self) -> None:
        for target in (
            "169.254.169.254",
            "169.254.170.2",
            "100.100.100.200",
            "fe80::1",
        ):
            with self.subTest(target=target), self.assertRaisesRegex(
                ValueError,
                "private network",
            ):
                validate_http_url(
                    f"http://[{target}]/v1" if ":" in target else f"http://{target}/v1",
                    require_private=True,
                )

        for target in ("127.0.0.1", "10.0.0.2", "192.168.1.2", "[fd00::1]"):
            with self.subTest(target=target):
                self.assertEqual(
                    f"http://{target}/v1",
                    validate_http_url(
                        f"http://{target}/v1",
                        require_private=True,
                    ),
                )

    def test_openai_provider_enforces_private_target_at_request_time(self) -> None:
        provider = OpenAICompatibleProvider(
            OpenAICompatibleSettings(
                api_key="test-key",
                model="local-model",
                base_url="http://gb10.local:4000/v1",
                require_private_network=True,
            )
        )
        response = MagicMock()
        response.read.return_value = b'{"choices":[]}'
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        with patch(
            "echobot.providers.openai_compatible.open_http_url",
            return_value=response,
        ) as open_url:
            provider._post_json({"model": "local-model", "messages": []})

        self.assertTrue(open_url.call_args.kwargs["require_private"])

    def test_private_connection_rejects_mixed_dns_before_opening_a_socket(self) -> None:
        addresses = [
            (2, 1, 6, "", ("10.0.0.2", 4000)),
            (2, 1, 6, "", ("8.8.8.8", 4000)),
        ]

        with (
            patch("echobot.network.http.socket.getaddrinfo", return_value=addresses),
            patch("echobot.network.http.socket.socket") as socket_factory,
            self.assertRaisesRegex(ValueError, "private network"),
        ):
            _create_pinned_connection(
                "mixed.example",
                4000,
                timeout=1,
                source_address=None,
                allow_private=True,
                require_private=True,
            )

        socket_factory.assert_not_called()

    def test_private_only_redirect_rejects_a_public_target(self) -> None:
        handler = ValidatedRedirectHandler(
            allow_private=True,
            require_private=True,
        )

        with self.assertRaisesRegex(ValueError, "private network"):
            handler.redirect_request(
                Request("http://10.0.0.2:4000/v1"),
                MagicMock(),
                302,
                "Found",
                {},
                "https://8.8.8.8/v1",
            )

    def test_private_only_redirect_rejects_a_different_private_origin(self) -> None:
        handler = ValidatedRedirectHandler(
            allow_private=True,
            require_private=True,
        )

        with self.assertRaisesRegex(ValueError, "configured origin"):
            handler.redirect_request(
                Request("http://10.0.0.2:4000/v1/audio/speech"),
                MagicMock(),
                307,
                "Temporary Redirect",
                {},
                "http://10.0.0.3:4000/internal",
            )

    def test_private_connection_rejects_dns_to_metadata_before_socket(self) -> None:
        addresses = [(2, 1, 6, "", ("169.254.169.254", 80))]

        with (
            patch("echobot.network.http.socket.getaddrinfo", return_value=addresses),
            patch("echobot.network.http.socket.socket") as socket_factory,
            self.assertRaisesRegex(ValueError, "private network"),
        ):
            _create_pinned_connection(
                "model.local",
                80,
                timeout=1,
                source_address=None,
                allow_private=True,
                require_private=True,
            )

        socket_factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
