from __future__ import annotations

import asyncio
import base64
import json
import time
from io import BytesIO
from pathlib import Path
from urllib.parse import quote
from fastapi.testclient import TestClient
from PIL import Image
from echobot import AgentCore, AgentTraceStore, LLMMessage, LLMResponse, ToolCall
from echobot.attachments import AttachmentStore
from echobot.asr import ASRStatusSnapshot, ProviderStatusSnapshot, TranscriptionResult
from echobot.channels.platforms.telegram import TelegramChannel
from echobot.orchestration import (
    ApprovalResumeService,
    ConversationCoordinator,
    DecisionEngine,
    DurableRunStore,
    RoleCardRegistry,
    RoleplayEngine,
)
from echobot.providers.base import LLMProvider
from echobot.runtime.bootstrap import RuntimeContext, RuntimeOptions
from echobot.runtime.settings import (
    DEFAULT_SHELL_SAFETY_MODE,
    RuntimeConfigSnapshot,
    RuntimeControls,
    RuntimeSettingsStore,
)
from echobot.runtime.session_runner import SessionAgentRunner
from echobot.runtime.sessions import SessionStore
from echobot.tools import (
    ApprovalRequestStore,
    BaseTool,
    RequestUserInputTool,
    ToolDescriptor,
    ToolPolicy,
    ToolRegistry,
    ToolRisk,
)
from echobot.scheduling.cron import (
    CronJob,
    CronJobState,
    CronPayload,
    CronSchedule,
    CronService,
    CronStore,
)
from echobot.scheduling.heartbeat import HeartbeatService
from echobot.tts import SynthesizedSpeech, TTSProvider, TTSSynthesisOptions, TTSService, VoiceOption


def make_test_access_assertion(user_id: str) -> str:
    def encode(payload: dict[str, object]) -> str:
        raw_payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode({'email': user_id})}.test-signature"


def make_chat_png_bytes() -> bytes:
    image = Image.new("RGBA", (2, 2), (255, 0, 0, 128))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def make_chat_text_bytes() -> bytes:
    return "hello from uploaded file\n".encode("utf-8")


async def _start_ready_test_telegram(channel: TelegramChannel) -> None:
    channel._running = True


def _wait_for_session_messages(
    client: TestClient,
    session_name: str,
    message_count: int,
    *,
    attempts: int = 50,
) -> dict[str, object]:
    detail = client.get(f"/api/sessions/{quote(session_name)}")
    for _ in range(attempts):
        detail = client.get(f"/api/sessions/{quote(session_name)}")
        if detail.status_code == 200 and len(detail.json().get("history", [])) >= message_count:
            return detail.json()
        time.sleep(0.02)
    return detail.json()


class FakeProvider(LLMProvider):
    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del tools, tool_choice, temperature, max_tokens
        system_text = "\n".join(
            message.content_text
            for message in messages
            if getattr(message, "role", "") == "system"
        )
        user_text = messages[-1].content_text if messages else ""
        if "The system decided this request needs the full agent" in system_text:
            content = "working"
        elif user_text.startswith("The full agent finished the task."):
            content = "done"
        elif user_text.startswith("The full agent failed while handling the task."):
            content = "failed"
        else:
            content = "pong"
        return LLMResponse(
            message=LLMMessage(role="assistant", content=content),
            model="fake-model",
        )

    async def stream_generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ):
        response = await self.generate(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        content = response.message.content
        if not content:
            return
        midpoint = max(len(content) // 2, 1)
        yield content[:midpoint]
        if midpoint < len(content):
            yield content[midpoint:]


class SlowAgentProvider(LLMProvider):
    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del messages, tools, tool_choice, temperature, max_tokens
        await asyncio.sleep(2)
        return LLMResponse(
            message=LLMMessage(role="assistant", content="done-late"),
            model="slow-fake-model",
        )


class SlowAckProvider(FakeProvider):
    async def stream_generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ):
        response = await self.generate(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        content = response.message.content
        if not content:
            return
        midpoint = max(len(content) // 2, 1)
        yield content[:midpoint]
        await asyncio.sleep(0.1)
        if midpoint < len(content):
            yield content[midpoint:]


class ApprovalAgentProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def generate(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        temperature=None,
        max_tokens=None,
    ) -> LLMResponse:
        del tools, tool_choice, temperature, max_tokens
        self.calls += 1
        user_text = "\n".join(
            message.content_text for message in messages if message.role == "user"
        )
        tool_call_ids = {
            str(message.tool_call_id or "")
            for message in messages
            if message.role == "tool"
        }
        if any(message.role == "tool" for message in messages):
            if "ask follow-up" in user_text:
                follow_up = ToolCall(
                    id="approval-api-follow-up",
                    name="request_user_input",
                    arguments=json.dumps(
                        {
                            "prompt": "Which target file?",
                            "choices": ["a.txt", "b.txt"],
                        }
                    ),
                )
                return LLMResponse(
                    message=LLMMessage(
                        role="assistant",
                        content="",
                        tool_calls=[follow_up],
                    ),
                    model="approval-agent",
                    tool_calls=[follow_up],
                )
            if (
                "request second approval" in user_text
                and "approval-api-second-call" not in tool_call_ids
            ):
                second_call = ToolCall(
                    id="approval-api-second-call",
                    name="approval_api_write",
                    arguments='{"value":"second-approval"}',
                )
                return LLMResponse(
                    message=LLMMessage(
                        role="assistant",
                        content="",
                        tool_calls=[second_call],
                    ),
                    model="approval-agent",
                    tool_calls=[second_call],
                )
            return LLMResponse(
                message=LLMMessage(role="assistant", content="agent-finished"),
                model="approval-agent",
            )
        tool_call = ToolCall(
            id="approval-api-call",
            name="approval_api_write",
            arguments='{"value":"exact-original"}',
        )
        return LLMResponse(
            message=LLMMessage(
                role="assistant",
                content="",
                tool_calls=[tool_call],
            ),
            model="approval-agent",
            tool_calls=[tool_call],
        )


class ApprovalApiWriteTool(BaseTool):
    name = "approval_api_write"
    description = "Record one approval API test write."
    parameters = {
        "type": "object",
        "properties": {"value": {"type": "string"}},
        "required": ["value"],
        "additionalProperties": False,
    }
    tool_descriptor = ToolDescriptor(name=name, risk=ToolRisk.WRITE)

    def __init__(self) -> None:
        self.invocations: list[dict[str, object]] = []

    async def run(self, arguments: dict[str, object]):
        self.invocations.append(dict(arguments))
        return {"recorded": arguments["value"]}


class FakeTTSProvider(TTSProvider):
    name = "edge"
    label = "Fake Edge TTS"

    @property
    def default_voice(self) -> str:
        return "zh-CN-XiaoxiaoNeural"

    async def list_voices(self) -> list[VoiceOption]:
        return [
            VoiceOption(
                name="Microsoft Xiaoxiao Online (Natural)",
                short_name="zh-CN-XiaoxiaoNeural",
                locale="zh-CN",
                gender="Female",
                display_name="Xiaoxiao",
            ),
        ]

    async def synthesize(
        self,
        *,
        text: str,
        options: TTSSynthesisOptions | None = None,
    ) -> SynthesizedSpeech:
        selected_voice = (options.voice if options else None) or self.default_voice
        payload = f"fake-audio:{selected_voice}:{text}".encode("utf-8")
        return SynthesizedSpeech(
            audio_bytes=payload,
            content_type="audio/mpeg",
            file_extension="mp3",
            provider=self.name,
            voice=selected_voice,
        )


class FakeKokoroTTSProvider(TTSProvider):
    name = "kokoro"
    label = "Fake Sherpa Kokoro"

    @property
    def default_voice(self) -> str:
        return "zf_001"

    async def list_voices(self) -> list[VoiceOption]:
        return [
            VoiceOption(
                name="zf_001 (3)",
                short_name="zf_001",
                locale="zh-CN",
                gender="Female",
                display_name="Chinese zf_001",
            ),
            VoiceOption(
                name="af_maple (0)",
                short_name="af_maple",
                locale="en-US",
                gender="Female",
                display_name="American af_maple",
            ),
        ]

    async def synthesize(
        self,
        *,
        text: str,
        options: TTSSynthesisOptions | None = None,
    ) -> SynthesizedSpeech:
        selected_voice = (options.voice if options else None) or self.default_voice
        payload = f"fake-kokoro:{selected_voice}:{text}".encode("utf-8")
        return SynthesizedSpeech(
            audio_bytes=payload,
            content_type="audio/wav",
            file_extension="wav",
            provider=self.name,
            voice=selected_voice,
        )


class FakeRealtimeASRSession:
    async def accept_audio_bytes(self, audio_bytes: bytes) -> list[dict[str, object]]:
        if not audio_bytes:
            return []
        text = audio_bytes.decode("utf-8", errors="ignore").strip() or "voice"
        return [
            {
                "type": "transcript",
                "text": text,
                "language": "zh",
                "final": True,
                "start_ms": 0,
            }
        ]

    async def flush(self) -> list[dict[str, object]]:
        return []

    async def reset(self) -> None:
        return None


class FakeASRService:
    def __init__(self) -> None:
        self.selected_asr_provider = "fake-asr"

    async def on_startup(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def status_snapshot(self) -> ASRStatusSnapshot:
        return ASRStatusSnapshot(
            available=True,
            state="ready",
            detail="ASR ready",
            sample_rate=16000,
            selected_asr_provider=self.selected_asr_provider,
            selected_vad_provider="fake-vad",
            always_listen_supported=True,
            asr_providers=[
                ProviderStatusSnapshot(
                    kind="asr",
                    name="fake-asr",
                    label="Fake ASR",
                    selected=self.selected_asr_provider == "fake-asr",
                    available=True,
                    state="ready",
                    detail="ASR ready",
                    resource_directory="D:/fake-models/asr",
                ),
                ProviderStatusSnapshot(
                    kind="asr",
                    name="backup-asr",
                    label="Backup ASR",
                    selected=self.selected_asr_provider == "backup-asr",
                    available=True,
                    state="ready",
                    detail="Backup ASR ready",
                    resource_directory="D:/fake-models/asr-backup",
                ),
            ],
            vad_providers=[
                ProviderStatusSnapshot(
                    kind="vad",
                    name="fake-vad",
                    label="Fake VAD",
                    selected=True,
                    available=True,
                    state="ready",
                    detail="VAD ready",
                    resource_directory="D:/fake-models/vad",
                )
            ],
        )

    async def transcribe_wav_bytes(
        self,
        audio_bytes: bytes,
        *,
        policy=None,
    ) -> TranscriptionResult:
        del policy
        text = f"voice-{len(audio_bytes)}" if audio_bytes else ""
        return TranscriptionResult(text=text, language="zh")

    async def create_realtime_session(self, *, policy=None) -> FakeRealtimeASRSession:
        del policy
        return FakeRealtimeASRSession()

    async def set_selected_asr_provider(self, provider_name: str) -> None:
        normalized_name = provider_name.strip()
        if normalized_name not in {"fake-asr", "backup-asr"}:
            raise ValueError(f"Unknown ASR provider: {provider_name}")
        self.selected_asr_provider = normalized_name


def build_test_context(options: RuntimeOptions) -> RuntimeContext:
    workspace = (options.workspace or Path(".")).resolve()
    storage_root = _storage_root_for_options(options, workspace)
    agent = AgentCore(FakeProvider())
    session_store = SessionStore(storage_root / "sessions")
    agent_session_store = SessionStore(storage_root / "agent_sessions")
    trace_store = AgentTraceStore(storage_root / "agent_traces")
    session_runner = SessionAgentRunner(
        agent,
        agent_session_store,
        trace_store=trace_store,
    )
    role_registry = RoleCardRegistry.discover(project_root=workspace)
    coordinator = ConversationCoordinator(
        session_store=session_store,
        agent_runner=session_runner,
        decision_engine=DecisionEngine(),
        roleplay_engine=RoleplayEngine(AgentCore(FakeProvider()), role_registry),
        role_registry=role_registry,
        delegated_ack_enabled=_delegated_ack_enabled(options),
    )
    heartbeat_service = None
    if not options.no_heartbeat:
        heartbeat_service = HeartbeatService(
            heartbeat_file=workspace / ".echobot" / "HEARTBEAT.md",
            provider=FakeProvider(),
            interval_seconds=60,
        )
    return RuntimeContext(
        workspace=workspace,
        attachment_store=AttachmentStore(storage_root / "attachments"),
        supports_image_input=True,
        agent=agent,
        session_store=session_store,
        agent_session_store=agent_session_store,
        session=None,
        tool_registry=None,
        skill_registry=None,
        cron_service=CronService(storage_root / "cron" / "jobs.json"),
        heartbeat_service=heartbeat_service,
        session_runner=session_runner,
        coordinator=coordinator,
        role_registry=role_registry,
        memory_support=None,
        heartbeat_file_path=storage_root / "HEARTBEAT.md",
        heartbeat_interval_seconds=60,
        tool_registry_factory=lambda *_args: None,
        runtime_controls=_runtime_controls(options),
        default_runtime_config=_default_runtime_config(options),
        storage_root=storage_root,
    )


def build_slow_agent_test_context(options: RuntimeOptions) -> RuntimeContext:
    workspace = (options.workspace or Path(".")).resolve()
    storage_root = _storage_root_for_options(options, workspace)
    agent = AgentCore(SlowAgentProvider())
    session_store = SessionStore(storage_root / "sessions")
    agent_session_store = SessionStore(storage_root / "agent_sessions")
    trace_store = AgentTraceStore(storage_root / "agent_traces")
    session_runner = SessionAgentRunner(
        agent,
        agent_session_store,
        trace_store=trace_store,
    )
    role_registry = RoleCardRegistry.discover(project_root=workspace)
    coordinator = ConversationCoordinator(
        session_store=session_store,
        agent_runner=session_runner,
        decision_engine=DecisionEngine(),
        roleplay_engine=RoleplayEngine(AgentCore(FakeProvider()), role_registry),
        role_registry=role_registry,
        delegated_ack_enabled=_delegated_ack_enabled(options),
    )
    heartbeat_service = None
    if not options.no_heartbeat:
        heartbeat_service = HeartbeatService(
            heartbeat_file=workspace / ".echobot" / "HEARTBEAT.md",
            provider=FakeProvider(),
            interval_seconds=60,
        )
    return RuntimeContext(
        workspace=workspace,
        attachment_store=AttachmentStore(storage_root / "attachments"),
        supports_image_input=True,
        agent=agent,
        session_store=session_store,
        agent_session_store=agent_session_store,
        session=None,
        tool_registry=None,
        skill_registry=None,
        cron_service=CronService(storage_root / "cron" / "jobs.json"),
        heartbeat_service=heartbeat_service,
        session_runner=session_runner,
        coordinator=coordinator,
        role_registry=role_registry,
        memory_support=None,
        heartbeat_file_path=storage_root / "HEARTBEAT.md",
        heartbeat_interval_seconds=60,
        tool_registry_factory=lambda *_args: None,
        runtime_controls=_runtime_controls(options),
        default_runtime_config=_default_runtime_config(options),
        storage_root=storage_root,
    )


def build_slow_ack_test_context(options: RuntimeOptions) -> RuntimeContext:
    workspace = (options.workspace or Path(".")).resolve()
    storage_root = _storage_root_for_options(options, workspace)
    agent = AgentCore(FakeProvider())
    session_store = SessionStore(storage_root / "sessions")
    agent_session_store = SessionStore(storage_root / "agent_sessions")
    trace_store = AgentTraceStore(storage_root / "agent_traces")
    session_runner = SessionAgentRunner(
        agent,
        agent_session_store,
        trace_store=trace_store,
    )
    role_registry = RoleCardRegistry.discover(project_root=workspace)
    coordinator = ConversationCoordinator(
        session_store=session_store,
        agent_runner=session_runner,
        decision_engine=DecisionEngine(),
        roleplay_engine=RoleplayEngine(AgentCore(SlowAckProvider()), role_registry),
        role_registry=role_registry,
        delegated_ack_enabled=_delegated_ack_enabled(options),
    )
    heartbeat_service = None
    if not options.no_heartbeat:
        heartbeat_service = HeartbeatService(
            heartbeat_file=workspace / ".echobot" / "HEARTBEAT.md",
            provider=FakeProvider(),
            interval_seconds=60,
        )
    return RuntimeContext(
        workspace=workspace,
        attachment_store=AttachmentStore(storage_root / "attachments"),
        supports_image_input=True,
        agent=agent,
        session_store=session_store,
        agent_session_store=agent_session_store,
        session=None,
        tool_registry=None,
        skill_registry=None,
        cron_service=CronService(storage_root / "cron" / "jobs.json"),
        heartbeat_service=heartbeat_service,
        session_runner=session_runner,
        coordinator=coordinator,
        role_registry=role_registry,
        memory_support=None,
        heartbeat_file_path=storage_root / "HEARTBEAT.md",
        heartbeat_interval_seconds=60,
        tool_registry_factory=lambda *_args: None,
        runtime_controls=_runtime_controls(options),
        default_runtime_config=_default_runtime_config(options),
        storage_root=storage_root,
    )


def build_approval_test_context(options: RuntimeOptions) -> RuntimeContext:
    workspace = (options.workspace or Path(".")).resolve()
    storage_root = _storage_root_for_options(options, workspace)
    owner_user_id = str(options.owner_user_id or "").strip() or "local"
    provider = ApprovalAgentProvider()
    agent = AgentCore(provider)
    session_store = SessionStore(storage_root / "sessions")
    agent_session_store = SessionStore(storage_root / "agent_sessions")
    trace_store = AgentTraceStore(storage_root / "agent_traces")
    approval_store = ApprovalRequestStore(
        storage_root / "approvals" / "approvals.sqlite3"
    )
    durable_run_store = DurableRunStore(
        storage_root / "agent_runs" / "runs.sqlite3"
    )
    write_tool = ApprovalApiWriteTool()

    def tool_registry_factory(_session_name: str, _scheduled: bool):
        return ToolRegistry(
            [write_tool, RequestUserInputTool()],
            policy=ToolPolicy(),
            approval_store=approval_store,
        )

    session_runner = SessionAgentRunner(
        agent,
        agent_session_store,
        tool_registry_factory=tool_registry_factory,
        trace_store=trace_store,
    )
    role_registry = RoleCardRegistry.discover(project_root=workspace)
    approval_resume_service = ApprovalResumeService(
        approval_store=approval_store,
        durable_run_store=durable_run_store,
        session_runner=session_runner,
    )
    coordinator = ConversationCoordinator(
        session_store=session_store,
        agent_runner=session_runner,
        decision_engine=DecisionEngine(),
        roleplay_engine=RoleplayEngine(AgentCore(FakeProvider()), role_registry),
        role_registry=role_registry,
        delegated_ack_enabled=False,
        approval_resume_service=approval_resume_service,
    )
    return RuntimeContext(
        workspace=workspace,
        attachment_store=AttachmentStore(storage_root / "attachments"),
        supports_image_input=True,
        agent=agent,
        session_store=session_store,
        agent_session_store=agent_session_store,
        session=None,
        tool_registry=tool_registry_factory("default", False),
        skill_registry=None,
        cron_service=CronService(storage_root / "cron" / "jobs.json"),
        heartbeat_service=None,
        session_runner=session_runner,
        coordinator=coordinator,
        role_registry=role_registry,
        memory_support=None,
        heartbeat_file_path=storage_root / "HEARTBEAT.md",
        heartbeat_interval_seconds=60,
        tool_registry_factory=tool_registry_factory,
        runtime_controls=_runtime_controls(options),
        default_runtime_config=_default_runtime_config(options),
        storage_root=storage_root,
        owner_user_id=owner_user_id,
        approval_store=approval_store,
        durable_run_store=durable_run_store,
    )


def build_test_tts_service(_workspace: Path) -> TTSService:
    return TTSService(
        {
            "edge": FakeTTSProvider(),
            "kokoro": FakeKokoroTTSProvider(),
        },
        default_provider="edge",
    )


def build_test_asr_service(_workspace: Path) -> FakeASRService:
    return FakeASRService()


def _storage_root_for_options(options: RuntimeOptions, workspace: Path) -> Path:
    if options.storage_root is None:
        return workspace / ".echobot"
    storage_root = Path(options.storage_root).expanduser()
    if storage_root.is_absolute():
        return storage_root.resolve()
    return (workspace / storage_root).resolve()


def _delegated_ack_enabled(options: RuntimeOptions) -> bool:
    if options.delegated_ack_enabled is None:
        store = RuntimeSettingsStore(
            (options.workspace or Path(".")).resolve()
            / ".echobot"
            / "runtime_settings.json",
        )
        return store.load().delegated_ack_enabled is not False
    return bool(options.delegated_ack_enabled)


def _runtime_controls(options: RuntimeOptions) -> RuntimeControls:
    store = RuntimeSettingsStore(
        (options.workspace or Path(".")).resolve()
        / ".echobot"
        / "runtime_settings.json",
    )
    settings = store.load()
    shell_safety_mode = settings.shell_safety_mode or DEFAULT_SHELL_SAFETY_MODE
    return RuntimeControls(
        shell_safety_mode=shell_safety_mode,
        file_write_enabled=(
            True if settings.file_write_enabled is None else settings.file_write_enabled
        ),
        cron_mutation_enabled=(
            True
            if settings.cron_mutation_enabled is None
            else settings.cron_mutation_enabled
        ),
        web_private_network_enabled=(
            False
            if settings.web_private_network_enabled is None
            else settings.web_private_network_enabled
        ),
    )


def _default_runtime_config(options: RuntimeOptions) -> RuntimeConfigSnapshot:
    return RuntimeConfigSnapshot(
        delegated_ack_enabled=(
            True
            if options.delegated_ack_enabled is None
            else bool(options.delegated_ack_enabled)
        ),
        shell_safety_mode=DEFAULT_SHELL_SAFETY_MODE,
        file_write_enabled=True,
        cron_mutation_enabled=True,
        web_private_network_enabled=False,
    )


def write_test_live2d_model(workspace: Path) -> None:
    model_dir = workspace / ".echobot" / "live2d" / "兔兔"
    texture_dir = model_dir / "兔兔 .4096"
    texture_dir.mkdir(parents=True, exist_ok=True)

    model_payload = {
        "Version": 3,
        "FileReferences": {
            "Moc": "兔兔 .moc3",
            "Textures": [
                "兔兔 .4096/texture_00.png",
            ],
            "DisplayInfo": "兔兔 .cdi3.json",
        },
    }
    display_info_payload = {
        "Version": 3,
        "Parameters": [
            {"Id": "ParamMouthOpenY", "Name": "嘴巴开合"},
            {"Id": "ParamMouthForm", "Name": "嘴型"},
        ],
    }

    (model_dir / "兔兔 .model3.json").write_text(
        json.dumps(model_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "兔兔 .cdi3.json").write_text(
        json.dumps(display_info_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "兔兔 .moc3").write_bytes(b"fake-moc3")
    (texture_dir / "texture_00.png").write_bytes(b"fake-png")


def write_test_hiyori_live2d_model(workspace: Path) -> None:
    model_dir = workspace / ".echobot" / "live2d" / "hiyori_pro_en" / "runtime"
    texture_dir = model_dir / "hiyori_pro_t11.2048"
    texture_dir.mkdir(parents=True, exist_ok=True)

    model_payload = {
        "Version": 3,
        "FileReferences": {
            "Moc": "hiyori_pro_t11.moc3",
            "Textures": [
                "hiyori_pro_t11.2048/texture_00.png",
            ],
            "DisplayInfo": "hiyori_pro_t11.cdi3.json",
        },
    }
    display_info_payload = {
        "Version": 3,
        "Parameters": [
            {"Id": "ParamMouthOpenY", "Name": "Mouth Open"},
            {"Id": "ParamMouthForm", "Name": "Mouth Form"},
        ],
    }

    (model_dir / "hiyori_pro_t11.model3.json").write_text(
        json.dumps(model_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "hiyori_pro_t11.cdi3.json").write_text(
        json.dumps(display_info_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "hiyori_pro_t11.moc3").write_bytes(b"fake-moc3")
    (texture_dir / "texture_00.png").write_bytes(b"fake-png")


def write_test_vtube_live2d_model(workspace: Path) -> None:
    model_dir = workspace / ".echobot" / "live2d" / "yumi"
    texture_dir = model_dir / "textures"
    texture_dir.mkdir(parents=True, exist_ok=True)

    model_payload = {
        "Version": 3,
        "FileReferences": {
            "Moc": "yumi.moc3",
            "Textures": [
                "textures/texture_00.png",
            ],
            "DisplayInfo": "yumi.cdi3.json",
        },
        "Groups": [
            {
                "Target": "Parameter",
                "Name": "LipSync",
                "Ids": ["ParamMouthOpenY"],
            },
        ],
    }
    display_info_payload = {
        "Version": 3,
        "Parameters": [
            {"Id": "ParamMouthOpenY", "Name": "Mouth Open"},
            {"Id": "ParamMouthForm", "Name": "Mouth Form"},
            {"Id": "ParamEyeSmile", "Name": "Smile"},
        ],
    }
    vtube_payload = {
        "FileReferences": {
            "Model": "yumi.model3.json",
            "IdleAnimation": "wave.motion3.json",
        },
        "Hotkeys": [
            {
                "HotkeyID": "hk_exp_smile",
                "Name": "Smile",
                "Action": "ToggleExpression",
                "File": "smile.exp3.json",
                "Triggers": {
                    "Trigger1": "Alt",
                    "Trigger2": "N1",
                    "Trigger3": "",
                    "ScreenButton": -1,
                },
            },
            {
                "HotkeyID": "hk_motion_wave",
                "Name": "Wave",
                "Action": "TriggerAnimation",
                "File": "wave.motion3.json",
                "Triggers": {
                    "Trigger1": "LeftControl",
                    "Trigger2": "F3",
                    "Trigger3": "",
                    "ScreenButton": -1,
                },
            },
            {
                "HotkeyID": "hk_clear",
                "Name": "Clear Expressions",
                "Action": "RemoveAllExpressions",
                "File": "",
                "Triggers": {
                    "Trigger1": "LeftControl",
                    "Trigger2": "Tab",
                    "Trigger3": "Space",
                    "ScreenButton": -1,
                },
            },
        ],
    }
    smile_expression_payload = {
        "Type": "Live2D Expression",
        "Parameters": [
            {"Id": "ParamEyeSmile", "Value": 1.0, "Blend": "Add"},
        ],
    }
    sad_expression_payload = {
        "Type": "Live2D Expression",
        "Parameters": [
            {"Id": "ParamMouthForm", "Value": -1.0, "Blend": "Set"},
        ],
    }
    motion_payload = {
        "Version": 3,
        "Meta": {
            "Duration": 1.0,
            "Loop": False,
            "AreBeziersRestricted": True,
            "CurveCount": 0,
            "TotalSegmentCount": 0,
            "TotalPointCount": 0,
            "UserDataCount": 0,
            "TotalUserDataSize": 0,
            "Fps": 30,
        },
        "Curves": [],
        "UserData": [],
    }
    annotations_payload = {
        "version": 1,
        "expressions": {
            "smile.exp3.json": "默认笑脸",
        },
        "motions": {},
        "hotkeys": {},
    }

    (model_dir / "yumi.model3.json").write_text(
        json.dumps(model_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "yumi.cdi3.json").write_text(
        json.dumps(display_info_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "yumi.vtube.json").write_text(
        json.dumps(vtube_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "smile.exp3.json").write_text(
        json.dumps(smile_expression_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "sad.exp3.json").write_text(
        json.dumps(sad_expression_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "wave.motion3.json").write_text(
        json.dumps(motion_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "jump.motion3.json").write_text(
        json.dumps(motion_payload, ensure_ascii=False),
        encoding="utf-8",
    )
    (model_dir / "echobot.live2d.json").write_text(
        json.dumps(annotations_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (model_dir / "yumi.moc3").write_bytes(b"fake-yumi-moc3")
    (texture_dir / "texture_00.png").write_bytes(b"fake-png")


def write_test_split_runtime_live2d_models(workspace: Path) -> None:
    base_dir = workspace / ".echobot" / "live2d" / "duo"
    runtime_specs = [
        {
            "runtime_name": "alpha",
            "model_name": "alpha",
            "parameter_id": "ParamAlphaSmile",
            "default_note": "alpha default note",
            "function_key": "F1",
        },
        {
            "runtime_name": "beta",
            "model_name": "beta",
            "parameter_id": "ParamBetaSmile",
            "default_note": "beta default note",
            "function_key": "F2",
        },
    ]

    for runtime_spec in runtime_specs:
        runtime_dir = base_dir / runtime_spec["runtime_name"]
        texture_dir = runtime_dir / "textures"
        texture_dir.mkdir(parents=True, exist_ok=True)

        model_payload = {
            "Version": 3,
            "FileReferences": {
                "Moc": f"{runtime_spec['model_name']}.moc3",
                "Textures": [
                    "textures/texture_00.png",
                ],
                "DisplayInfo": f"{runtime_spec['model_name']}.cdi3.json",
            },
        }
        display_info_payload = {
            "Version": 3,
            "Parameters": [
                {"Id": "ParamMouthOpenY", "Name": "Mouth Open"},
                {"Id": runtime_spec["parameter_id"], "Name": "Smile"},
            ],
        }
        vtube_payload = {
            "FileReferences": {
                "Model": f"{runtime_spec['model_name']}.model3.json",
            },
            "Hotkeys": [
                {
                    "HotkeyID": "hk_smile",
                    "Name": "Smile",
                    "Action": "ToggleExpression",
                    "File": "smile.exp3.json",
                    "Triggers": {
                        "Trigger1": "LeftControl",
                        "Trigger2": runtime_spec["function_key"],
                        "Trigger3": "",
                        "ScreenButton": -1,
                    },
                },
            ],
        }
        expression_payload = {
            "Type": "Live2D Expression",
            "Parameters": [
                {"Id": runtime_spec["parameter_id"], "Value": 1.0, "Blend": "Add"},
            ],
        }
        annotations_payload = {
            "version": 1,
            "expressions": {
                "smile.exp3.json": runtime_spec["default_note"],
            },
            "motions": {},
            "hotkeys": {},
        }

        (runtime_dir / f"{runtime_spec['model_name']}.model3.json").write_text(
            json.dumps(model_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        (runtime_dir / f"{runtime_spec['model_name']}.cdi3.json").write_text(
            json.dumps(display_info_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        (runtime_dir / f"{runtime_spec['model_name']}.vtube.json").write_text(
            json.dumps(vtube_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        (runtime_dir / "smile.exp3.json").write_text(
            json.dumps(expression_payload, ensure_ascii=False),
            encoding="utf-8",
        )
        (runtime_dir / "echobot.live2d.json").write_text(
            json.dumps(annotations_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (runtime_dir / f"{runtime_spec['model_name']}.moc3").write_bytes(b"fake-moc3")
        (texture_dir / "texture_00.png").write_bytes(b"fake-png")


def write_test_cron_jobs(workspace: Path) -> None:
    cron_store_path = workspace / ".echobot" / "cron" / "jobs.json"
    cron_store_path.parent.mkdir(parents=True, exist_ok=True)
    store = CronStore(
        jobs=[
            CronJob(
                id="job_enabled",
                name="Morning summary",
                enabled=True,
                schedule=CronSchedule(kind="every", every_seconds=3600),
                payload=CronPayload(
                    kind="agent",
                    content="Summarize today's priorities",
                    session_name="default",
                ),
                state=CronJobState(
                    next_run_at="2030-01-01T09:00:00+08:00",
                    last_run_at="2030-01-01T08:00:00+08:00",
                    last_status="ok",
                ),
                created_at="2030-01-01T07:30:00+08:00",
                updated_at="2030-01-01T08:00:00+08:00",
            ),
            CronJob(
                id="job_disabled",
                name="Disabled reminder",
                enabled=False,
                schedule=CronSchedule(kind="cron", expr="0 9 * * 1-5", timezone="Asia/Shanghai"),
                payload=CronPayload(
                    kind="text",
                    content="Standup time",
                    session_name="team",
                ),
                state=CronJobState(
                    last_run_at="2030-01-01T07:55:00+08:00",
                    last_status="error",
                    last_error="network timeout",
                ),
                created_at="2030-01-01T07:00:00+08:00",
                updated_at="2030-01-01T07:55:00+08:00",
            ),
        ]
    )
    cron_store_path.write_text(
        json.dumps(store.to_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def write_test_heartbeat_file(workspace: Path, content: str) -> None:
    heartbeat_file_path = workspace / ".echobot" / "HEARTBEAT.md"
    heartbeat_file_path.parent.mkdir(parents=True, exist_ok=True)
    heartbeat_file_path.write_text(content, encoding="utf-8")


def update_split_model_profile(
    client: TestClient,
    profile_id: str,
    *,
    label: str | None = None,
    chat: dict[str, object] | None = None,
    tts: dict[str, object] | None = None,
    asr: dict[str, object] | None = None,
    live2d: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
):
    if label is not None or chat is not None:
        body: dict[str, object] = {}
        if label is not None:
            body["name"] = label
        if chat:
            body.update(chat)
        response = client.patch(
            f"/api/llm-models/{profile_id}",
            headers=headers,
            json=body,
        )
        if response.status_code >= 400:
            return response

    if label is not None or tts is not None or asr is not None:
        body = {}
        if label is not None:
            body["name"] = label
        if tts is not None:
            body["tts"] = tts
        if asr is not None:
            body["stt"] = asr
        response = client.patch(
            f"/api/voice-models/{profile_id}",
            headers=headers,
            json=body,
        )
        if response.status_code >= 400:
            return response

    if label is not None or live2d is not None:
        body = {}
        if label is not None:
            body["name"] = label
        if live2d is not None:
            body["selection_key"] = live2d.get("selection_key", "")
        response = client.patch(
            f"/api/live2d-models/{profile_id}",
            headers=headers,
            json=body,
        )
        if response.status_code >= 400:
            return response

    return client.get(f"/api/model-profiles/{profile_id}", headers=headers)


def create_split_model_profile(
    client: TestClient,
    *,
    name: str,
    source_profile_id: str | None = None,
    headers: dict[str, str] | None = None,
):
    body = {"name": name, "source_profile_id": source_profile_id}
    llm = client.post("/api/llm-models", headers=headers, json=body)
    if llm.status_code >= 400:
        return llm
    voice = client.post("/api/voice-models", headers=headers, json=body)
    if voice.status_code >= 400:
        return voice
    live2d = client.post("/api/live2d-models", headers=headers, json=body)
    if live2d.status_code >= 400:
        return live2d
    return client.get(f"/api/model-profiles/{llm.json()['id']}", headers=headers)


def activate_split_model_profile(
    client: TestClient,
    profile_id: str,
    *,
    headers: dict[str, str] | None = None,
):
    llm = client.post(f"/api/llm-models/{profile_id}/activate", headers=headers)
    if llm.status_code >= 400:
        return llm
    voice = client.post(f"/api/voice-models/{profile_id}/activate", headers=headers)
    if voice.status_code >= 400:
        return voice
    live2d = client.post(f"/api/live2d-models/{profile_id}/activate", headers=headers)
    if live2d.status_code >= 400:
        return live2d
    return client.get("/api/model-profiles", headers=headers)


def delete_split_model_profile(
    client: TestClient,
    profile_id: str,
    *,
    headers: dict[str, str] | None = None,
):
    llm = client.delete(f"/api/llm-models/{profile_id}", headers=headers)
    if llm.status_code >= 400:
        return llm
    voice = client.delete(f"/api/voice-models/{profile_id}", headers=headers)
    if voice.status_code >= 400:
        return voice
    live2d = client.delete(f"/api/live2d-models/{profile_id}", headers=headers)
    if live2d.status_code >= 400:
        return live2d
    return client.get("/api/model-profiles", headers=headers)


def set_character_model_binding(
    client: TestClient,
    role_name: str,
    profile_id: str,
    *,
    headers: dict[str, str] | None = None,
):
    return client.patch(
        f"/api/character-profiles/{role_name}",
        headers=headers,
        json={"model_profile_id": profile_id},
    )


def clear_character_model_binding(
    client: TestClient,
    role_name: str,
    *,
    headers: dict[str, str] | None = None,
):
    return client.patch(
        f"/api/character-profiles/{role_name}",
        headers=headers,
        json={"clear_model_profile_binding": True},
    )
