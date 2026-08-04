from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from echobot.app import create_app
from echobot.runtime.bootstrap import RuntimeOptions
from echobot.runtime.session_policy import SessionExecutionPolicy

from test_app_api import (
    FakeASRService,
    build_test_context,
    build_test_tts_service,
)


class _PolicyRecordingASRService(FakeASRService):
    def __init__(self) -> None:
        super().__init__()
        self.http_policies: list[SessionExecutionPolicy | None] = []
        self.websocket_policies: list[SessionExecutionPolicy | None] = []
        self.realtime_session: _RecordingRealtimeASRSession | None = None

    async def transcribe_wav_bytes(
        self,
        audio_bytes: bytes,
        *,
        policy: SessionExecutionPolicy | None = None,
    ):
        self.http_policies.append(policy)
        return await super().transcribe_wav_bytes(audio_bytes)

    async def create_realtime_session(
        self,
        *,
        policy: SessionExecutionPolicy | None = None,
    ):
        self.websocket_policies.append(policy)
        self.realtime_session = _RecordingRealtimeASRSession()
        return self.realtime_session


class _RecordingRealtimeASRSession:
    def __init__(self) -> None:
        self.accept_calls = 0
        self.flush_calls = 0
        self.reset_calls = 0

    async def accept_audio_bytes(self, _audio_bytes: bytes):
        self.accept_calls += 1
        return []

    async def flush(self):
        self.flush_calls += 1
        return []

    async def reset(self) -> None:
        self.reset_calls += 1


def _build_app(workspace: Path, asr_service: _PolicyRecordingASRService):
    return create_app(
        runtime_options=RuntimeOptions(
            workspace=workspace,
            no_tools=True,
            no_skills=True,
            no_memory=True,
            no_heartbeat=True,
        ),
        channel_config_path=workspace / ".echobot" / "channels.json",
        context_builder=build_test_context,
        tts_service_builder=build_test_tts_service,
        asr_service_builder=lambda _workspace: asr_service,
    )


def _create_private_session(client: TestClient, name: str = "private") -> None:
    created = client.post("/api/sessions", json={"name": name})
    assert created.status_code == 200
    updated = client.put(
        f"/api/sessions/{name}/runtime-overrides",
        json={"privacy_mode": True},
    )
    assert updated.status_code == 200


def test_tts_uses_explicit_session_policy_and_default_behavior_remains_compatible() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            created_normal = client.post("/api/sessions", json={"name": "normal"})
            assert created_normal.status_code == 200
            _create_private_session(client)
            normal = client.post(
                "/api/web/tts?session_name=normal",
                json={"text": "normal", "provider": "edge"},
            )
            private = client.post(
                "/api/web/tts?session_name=private",
                json={"text": "private", "provider": "edge"},
            )

    assert normal.status_code == 200
    assert private.status_code == 503
    assert "Privacy Mode" in private.json()["detail"]


def test_asr_http_and_websocket_receive_explicit_session_policy() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            _create_private_session(client)
            response = client.post(
                "/api/web/asr?session_name=private",
                content=b"fake-wav",
                headers={"content-type": "audio/wav"},
            )
            with client.websocket_connect(
                "/api/web/asr/ws?session_name=private",
            ) as websocket:
                assert websocket.receive_json()["type"] == "ready"

    assert response.status_code == 200
    assert asr_service.http_policies[-1].privacy_mode
    assert asr_service.websocket_policies[-1].privacy_mode


def test_speech_rejects_unknown_session_before_provider_execution() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            response = client.post(
                "/api/web/asr?session_name=missing",
                content=b"fake-wav",
                headers={"content-type": "audio/wav"},
            )

    assert response.status_code == 404
    assert asr_service.http_policies == []


def test_asr_websocket_discards_audio_after_session_policy_changes() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            created = client.post("/api/sessions", json={"name": "voice"})
            assert created.status_code == 200
            with client.websocket_connect(
                "/api/web/asr/ws?session_name=voice",
            ) as websocket:
                assert websocket.receive_json()["type"] == "ready"
                updated = client.put(
                    "/api/sessions/voice/runtime-overrides",
                    json={"privacy_mode": True},
                )
                assert updated.status_code == 200
                websocket.send_bytes(b"must-not-transcribe")
                closed = websocket.receive()

    assert closed["type"] == "websocket.close"
    assert closed["code"] == 1008
    assert asr_service.realtime_session is not None
    assert asr_service.realtime_session.accept_calls == 0
    assert asr_service.realtime_session.flush_calls == 0
    assert asr_service.realtime_session.reset_calls == 1


def test_asr_websocket_discards_audio_after_session_is_deleted() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            created = client.post("/api/sessions", json={"name": "voice"})
            assert created.status_code == 200
            with client.websocket_connect(
                "/api/web/asr/ws?session_name=voice",
            ) as websocket:
                assert websocket.receive_json()["type"] == "ready"
                deleted = client.delete("/api/sessions/voice")
                assert deleted.status_code == 200
                websocket.send_bytes(b"must-not-cross-session-lifecycle")
                closed = websocket.receive()

    assert closed["type"] == "websocket.close"
    assert closed["code"] == 1008
    assert asr_service.realtime_session is not None
    assert asr_service.realtime_session.accept_calls == 0
    assert asr_service.realtime_session.flush_calls == 0
    assert asr_service.realtime_session.reset_calls == 1


def test_missing_session_name_uses_current_session_policy() -> None:
    with TemporaryDirectory() as temp_dir:
        asr_service = _PolicyRecordingASRService()
        with TestClient(_build_app(Path(temp_dir), asr_service)) as client:
            _create_private_session(client)
            selected = client.put("/api/sessions/current", json={"name": "private"})
            assert selected.status_code == 200
            response = client.post(
                "/api/web/tts",
                json={"text": "private", "provider": "edge"},
            )

    assert response.status_code == 503
    assert "Privacy Mode" in response.json()["detail"]
