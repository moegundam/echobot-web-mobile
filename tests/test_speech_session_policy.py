from __future__ import annotations

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from echobot.asr import ASRService, ProviderStatusSnapshot, TranscriptionResult
from echobot.asr.providers import ASRProvider, SherpaSenseVoiceASRProvider
from echobot.asr.vad import SileroVADProvider, VADProvider
from echobot.runtime.session_policy import SessionExecutionPolicy
from echobot.speech_policy import (
    LocalSpeechProvider,
    PrivateNetworkEnforceableSpeechProvider,
    bind_speech_execution_policy,
)
from echobot.tts import (
    SynthesizedSpeech,
    TTSProvider,
    TTSService,
    TTSSynthesisOptions,
)
from echobot.tts.providers.kokoro import KokoroTTSProvider


class _LocalTTSProvider(TTSProvider, LocalSpeechProvider):
    name = "local-tts"
    label = "Local TTS"
    local_execution = True

    def __init__(self) -> None:
        self.calls = 0

    @property
    def default_voice(self) -> str:
        return "local"

    async def synthesize(
        self,
        *,
        text: str,
        options: TTSSynthesisOptions | None = None,
    ) -> SynthesizedSpeech:
        self.calls += 1
        return SynthesizedSpeech(
            audio_bytes=text.encode(),
            content_type="audio/wav",
            file_extension="wav",
            provider=self.name,
            voice=(options.voice if options else None) or self.default_voice,
        )


class _ExternalTTSProvider(TTSProvider):
    name = "external-tts"
    label = "External TTS"

    def __init__(self) -> None:
        self.calls = 0

    @property
    def default_voice(self) -> str:
        return "external"

    async def synthesize(
        self,
        *,
        text: str,
        options: TTSSynthesisOptions | None = None,
    ) -> SynthesizedSpeech:
        self.calls += 1
        return SynthesizedSpeech(
            audio_bytes=text.encode(),
            content_type="audio/wav",
            file_extension="wav",
            provider=self.name,
            voice=(options.voice if options else None) or self.default_voice,
        )


class _PrivateBoundTTSProvider(
    _ExternalTTSProvider,
    PrivateNetworkEnforceableSpeechProvider,
):
    name = "private-capable-tts"

    def __init__(self, *, private_network_enforced: bool = False) -> None:
        super().__init__()
        self._private_network_enforced = private_network_enforced
        self.bound_provider: _PrivateBoundTTSProvider | None = None

    @property
    def private_network_enforced(self) -> bool:
        return self._private_network_enforced

    def for_private_network_only(self) -> "_PrivateBoundTTSProvider":
        self.bound_provider = _PrivateBoundTTSProvider(private_network_enforced=True)
        return self.bound_provider


class _LocalASRProvider(ASRProvider, LocalSpeechProvider):
    name = "local-asr"
    label = "Local ASR"
    local_execution = True

    def __init__(self) -> None:
        self.calls = 0

    async def status_snapshot(self) -> ProviderStatusSnapshot:
        return ProviderStatusSnapshot(
            kind="asr",
            name=self.name,
            label=self.label,
            selected=False,
            available=True,
            state="ready",
            detail="",
            resource_directory="",
        )

    async def transcribe_samples(self, samples: list[float]) -> TranscriptionResult:
        self.calls += 1
        return TranscriptionResult(text=f"samples-{len(samples)}")


class _ExternalASRProvider(ASRProvider):
    name = "external-asr"
    label = "External ASR"

    def __init__(self) -> None:
        self.calls = 0

    async def status_snapshot(self) -> ProviderStatusSnapshot:
        return ProviderStatusSnapshot(
            kind="asr",
            name=self.name,
            label=self.label,
            selected=False,
            available=True,
            state="ready",
            detail="",
            resource_directory="",
        )

    async def transcribe_samples(self, samples: list[float]) -> TranscriptionResult:
        self.calls += 1
        return TranscriptionResult(text=f"samples-{len(samples)}")


class SpeechSessionPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_privacy_mode_does_not_start_sensevoice_download(self) -> None:
        with TemporaryDirectory() as temp_dir, patch(
            "echobot.asr.providers.sherpa_sense_voice.sherpa_dependency_error_message",
            return_value=None,
        ):
            provider = SherpaSenseVoiceASRProvider(
                Path(temp_dir),
                auto_download=True,
            )
            with patch.object(
                provider._model_manager,
                "prepare_required_files",
            ) as prepare:
                service = ASRService(
                    {provider.name: provider},
                    {},
                    selected_asr_provider=provider.name,
                    selected_vad_provider=None,
                )
                with self.assertRaises(RuntimeError):
                    await service.transcribe_wav_bytes(
                        b"not-needed",
                        policy=SessionExecutionPolicy(privacy_mode=True),
                    )

        prepare.assert_not_called()

    async def test_privacy_mode_does_not_start_kokoro_download(self) -> None:
        with TemporaryDirectory() as temp_dir, patch(
            "echobot.tts.providers.kokoro.provider.kokoro_dependency_error_message",
            return_value=None,
        ):
            provider = KokoroTTSProvider(Path(temp_dir), auto_download=True)
            with patch.object(
                provider._model_manager,
                "prepare_required_files",
            ) as prepare:
                service = TTSService(
                    {provider.name: provider},
                    default_provider=provider.name,
                )
                with self.assertRaisesRegex(RuntimeError, "preloaded"):
                    await service.synthesize(
                        text="stay local",
                        policy=SessionExecutionPolicy(privacy_mode=True),
                    )

        prepare.assert_not_called()

    async def test_privacy_mode_does_not_start_silero_download(self) -> None:
        with TemporaryDirectory() as temp_dir, patch(
            "echobot.asr.vad.silero.sherpa_dependency_error_message",
            return_value=None,
        ):
            provider = SileroVADProvider(Path(temp_dir), auto_download=True)
            with patch.object(
                provider._model_manager,
                "prepare_required_files",
            ) as prepare:
                with (
                    bind_speech_execution_policy(
                        SessionExecutionPolicy(privacy_mode=True),
                    ),
                    self.assertRaises(RuntimeError),
                ):
                    await provider._require_runtime_ready()

        prepare.assert_not_called()

    async def test_privacy_mode_rejects_untrusted_vad_before_session_creation(
        self,
    ) -> None:
        class _UntrustedVAD(VADProvider):
            name = "untrusted-vad"
            label = "Untrusted VAD"

            async def status_snapshot(self) -> ProviderStatusSnapshot:
                return ProviderStatusSnapshot(
                    kind="vad",
                    name=self.name,
                    label=self.label,
                    selected=False,
                    available=True,
                    state="ready",
                    detail="",
                    resource_directory="",
                )

            async def create_session(self):
                raise AssertionError("untrusted VAD must not run")

        asr_provider = _LocalASRProvider()
        vad_provider = _UntrustedVAD()
        service = ASRService(
            {asr_provider.name: asr_provider},
            {vad_provider.name: vad_provider},
            selected_asr_provider=asr_provider.name,
            selected_vad_provider=vad_provider.name,
        )

        with self.assertRaisesRegex(RuntimeError, "Privacy Mode.*VAD"):
            await service.create_realtime_session(
                policy=SessionExecutionPolicy(privacy_mode=True),
            )

    async def test_local_execution_attribute_without_capability_is_rejected(self) -> None:
        class _SpoofedLocalProvider(_ExternalTTSProvider):
            local_execution = True

        provider = _SpoofedLocalProvider()
        service = TTSService({provider.name: provider}, default_provider=provider.name)

        with self.assertRaisesRegex(RuntimeError, "Privacy Mode.*TTS"):
            await service.synthesize(
                text="must not leave",
                policy=SessionExecutionPolicy(privacy_mode=True),
            )

        self.assertEqual(0, provider.calls)

    async def test_privacy_mode_allows_explicit_local_tts_provider(self) -> None:
        provider = _LocalTTSProvider()
        service = TTSService({provider.name: provider}, default_provider=provider.name)

        speech = await service.synthesize(
            text="private",
            policy=SessionExecutionPolicy(privacy_mode=True),
        )

        self.assertEqual(b"private", speech.audio_bytes)
        self.assertEqual(1, provider.calls)

    async def test_privacy_mode_rejects_tts_provider_without_safe_capability(self) -> None:
        provider = _ExternalTTSProvider()
        service = TTSService({provider.name: provider}, default_provider=provider.name)

        with self.assertRaisesRegex(RuntimeError, "Privacy Mode.*TTS"):
            await service.synthesize(
                text="must not leave",
                policy=SessionExecutionPolicy(privacy_mode=True),
            )

        self.assertEqual(0, provider.calls)

    async def test_privacy_mode_uses_private_bound_tts_provider(self) -> None:
        provider = _PrivateBoundTTSProvider()
        service = TTSService({provider.name: provider}, default_provider=provider.name)

        await service.synthesize(
            text="private",
            policy=SessionExecutionPolicy(privacy_mode=True),
        )

        self.assertIsNotNone(provider.bound_provider)
        self.assertTrue(provider.bound_provider.private_network_enforced)
        self.assertEqual(1, provider.bound_provider.calls)
        self.assertEqual(0, provider.calls)

    async def test_privacy_mode_allows_explicit_local_asr_provider(self) -> None:
        provider = _LocalASRProvider()
        service = ASRService(
            {provider.name: provider},
            {},
            selected_asr_provider=provider.name,
            selected_vad_provider=None,
        )

        with patch(
            "echobot.asr.service.read_wav_bytes",
            return_value=[0.1, 0.2],
        ):
            result = await service.transcribe_wav_bytes(
                b"wav",
                policy=SessionExecutionPolicy(privacy_mode=True),
            )

        self.assertEqual("samples-2", result.text)
        self.assertEqual(1, provider.calls)

    async def test_privacy_mode_rejects_asr_provider_without_safe_capability(self) -> None:
        provider = _ExternalASRProvider()
        service = ASRService(
            {provider.name: provider},
            {},
            selected_asr_provider=provider.name,
            selected_vad_provider=None,
        )

        with self.assertRaisesRegex(RuntimeError, "Privacy Mode.*ASR"):
            await service.transcribe_wav_bytes(
                b"wav",
                policy=SessionExecutionPolicy(privacy_mode=True),
            )

        self.assertEqual(0, provider.calls)

    async def test_non_private_session_keeps_existing_provider_behavior(self) -> None:
        provider = _ExternalTTSProvider()
        service = TTSService({provider.name: provider}, default_provider=provider.name)

        await service.synthesize(
            text="normal",
            policy=SessionExecutionPolicy(),
        )

        self.assertEqual(1, provider.calls)


if __name__ == "__main__":
    unittest.main()
