from __future__ import annotations

import asyncio
from importlib.metadata import version
from pathlib import Path
import re
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from echobot.channels import ChannelAddress, MessageBus, OutboundMessage
from echobot.channels.platforms.discord import DiscordChannel, load_discord


def test_locked_discord_sdk_processes_pcm_without_a_network_connection():
    root = Path(__file__).resolve().parents[1]
    sdk = load_discord()
    assert sdk is not None
    pin = version("discord.py")
    assert f"discord.py=={pin}" in (root / "requirements.in").read_text().splitlines()
    locks = []
    for name in ("requirements.txt", "requirements-dev.txt"):
        lock = (root / name).read_text().replace("\\\n", "")
        entries = [line for line in lock.splitlines() if line.startswith(("discord-py==", "audioop-lts=="))]
        assert len(entries) == 2
        assert any(line.startswith(f"discord-py=={pin} ") for line in entries)
        assert any(re.match(r"audioop-lts==[\d.]+ ; python_full_version >= '3\.13' ", line) for line in entries)
        assert all(re.search(r"--hash=sha256:[a-f0-9]{64}\b", line) for line in entries)
        locks.append(entries)
    assert locks[0] == locks[1]
    if sys.version_info >= (3, 13):
        assert any(line.startswith(f"audioop-lts=={version('audioop-lts')} ") for line in locks[0])

    class Sample(sdk.AudioSource):
        def read(self):
            return b"\x02\x00" * 16

    # This exercises the SDK's actual audioop implementation, with no bot tokens or audio devices.
    assert sdk.PCMVolumeTransformer(Sample(), volume=0.5).read() == b"\x01\x00" * 16


class DiscordChannelNativeTests(unittest.IsolatedAsyncioTestCase):
    def test_web_application_startup_does_not_load_optional_discord_voice_stack(self):
        subprocess.run(
            [sys.executable, "-c", "import sys, echobot.app; assert 'discord' not in sys.modules"],
            timeout=30, check=True,
        )

    async def test_webhook_only_start_needs_no_native_sdk(self):
        channel = DiscordChannel(SimpleNamespace(bot_token=""), MessageBus())
        with patch("echobot.channels.platforms.discord.load_discord", side_effect=AssertionError):
            await channel.start()
        self.assertTrue(channel._running)
        await channel.stop()

    async def test_missing_native_dependency_is_unavailable(self):
        channel = DiscordChannel(SimpleNamespace(bot_token="fixture"), MessageBus())
        with patch("echobot.channels.platforms.discord.import_module", side_effect=ImportError):
            with self.assertLogs("echobot.channels.platforms.discord", level="ERROR"):
                await channel.start()
        self.assertFalse(channel._running)
        self.assertIsNone(channel._client)

    async def test_native_client_start_and_cleanup_are_preserved(self):
        channel = DiscordChannel(SimpleNamespace(bot_token="fixture"), MessageBus())
        events = {}
        async def start(token):
            self.assertEqual(token, "fixture")
            await events["on_ready"]()
            self.assertTrue(channel._running)

        client = SimpleNamespace(
            user=None, event=lambda fn: events.setdefault(fn.__name__, fn), start=start,
        )
        sdk = SimpleNamespace(
            Intents=SimpleNamespace(default=SimpleNamespace), Client=lambda **kwargs: client,
        )
        with patch("echobot.channels.platforms.discord.load_discord", return_value=sdk):
            await channel.start()
        self.assertEqual(set(events), {"on_ready", "on_message"})
        self.assertFalse(channel._running)
        self.assertIsNone(channel._client)

    async def test_native_message_publishes_session_scoped_inbound(self) -> None:
        bus = MessageBus()
        channel = DiscordChannel(
            SimpleNamespace(
                allow_from=["42"],
                bot_token="",
                webhook_url="",
                channel_id="",
            ),
            bus,
        )
        message = SimpleNamespace(
            id=1001,
            content="ping",
            author=SimpleNamespace(
                id=42,
                name="allowed-user",
                display_name="Allowed User",
                bot=False,
            ),
            channel=SimpleNamespace(id=1234, parent_id=None),
            guild=SimpleNamespace(id=5678),
            attachments=[
                SimpleNamespace(
                    url="https://cdn.example.test/image.png",
                    filename="image.png",
                    content_type="image/png",
                    size=2048,
                ),
                SimpleNamespace(
                    url="https://cdn.example.test/notes.txt",
                    filename="notes.txt",
                    content_type="text/plain",
                    size=32,
                ),
            ],
        )

        await channel._on_message(message)
        inbound = await asyncio.wait_for(bus.consume_inbound(), timeout=0.2)

        self.assertEqual("discord", inbound.address.channel)
        self.assertEqual("1234", inbound.address.chat_id)
        self.assertEqual("42|allowed-user", inbound.sender_id)
        self.assertEqual("discord:42", inbound.address.user_id)
        self.assertEqual("ping", inbound.text)
        self.assertEqual(
            "https://cdn.example.test/image.png",
            inbound.image_urls[0]["url"],
        )
        self.assertEqual(
            "https://cdn.example.test/notes.txt",
            inbound.files[0]["download_url"],
        )
        self.assertTrue(inbound.metadata["native_bot"])

    async def test_native_message_respects_allow_from(self) -> None:
        bus = MessageBus()
        channel = DiscordChannel(
            SimpleNamespace(allow_from=["allowed-user"], webhook_url="", channel_id=""),
            bus,
        )
        message = SimpleNamespace(
            id=1002,
            content="blocked",
            author=SimpleNamespace(id=7, name="other-user", bot=False),
            channel=SimpleNamespace(id=1234, parent_id=None),
            guild=None,
            attachments=[],
        )

        await channel._on_message(message)

        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(bus.consume_inbound(), timeout=0.05)

    async def test_send_uses_native_bot_channel_when_webhook_is_absent(self) -> None:
        target = _FakeDiscordTarget()
        client = _FakeDiscordClient(target)
        bus = MessageBus()
        channel = DiscordChannel(
            SimpleNamespace(allow_from=[], webhook_url="", channel_id=""),
            bus,
        )
        channel._client = client

        await channel.send(
            OutboundMessage(
                address=ChannelAddress(channel="discord", chat_id="1234"),
                text="hello",
            )
        )

        self.assertEqual(1234, client.fetched_channel_id)
        self.assertEqual(["hello"], target.sent_messages)


class _FakeDiscordTarget:
    def __init__(self) -> None:
        self.sent_messages: list[str] = []

    async def send(self, text: str) -> None:
        self.sent_messages.append(text)


class _FakeDiscordClient:
    def __init__(self, target: _FakeDiscordTarget) -> None:
        self.target = target
        self.fetched_channel_id: int | None = None

    def get_channel(self, channel_id: int):
        return None

    async def fetch_channel(self, channel_id: int):
        self.fetched_channel_id = channel_id
        return self.target
