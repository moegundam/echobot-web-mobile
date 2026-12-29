from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..orchestration import (
    DEFAULT_ROUTE_MODE,
    RouteMode,
)
from ..session_contracts import MAX_SESSION_NAME_LENGTH


MAX_CHAT_IMAGES = 20
MAX_CHAT_FILES = 20
MAX_CHAT_PROMPT_LENGTH = 64 * 1024
MAX_TTS_TEXT_LENGTH = 8 * 1024


class ToolCallModel(BaseModel):
    id: str
    name: str
    arguments: str


class MessageModel(BaseModel):
    role: str
    content: str | list[dict[str, Any]]
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list[ToolCallModel] = Field(default_factory=list)


class SessionSummaryModel(BaseModel):
    name: str
    message_count: int
    updated_at: str
    role_name: str = "default"
    route_mode: RouteMode = DEFAULT_ROUTE_MODE
    channel_type: str = ""
    channel_integration_id: str = ""


class SessionSummaryPage(BaseModel):
    items: list[SessionSummaryModel]
    total: int
    page: int
    page_size: int
    pages: int


class SessionDetailModel(BaseModel):
    name: str
    updated_at: str
    compressed_summary: str = ""
    role_name: str = "default"
    route_mode: RouteMode = DEFAULT_ROUTE_MODE
    channel_type: str = ""
    channel_integration_id: str = ""
    history: list[MessageModel] = Field(default_factory=list)


class SessionSyncModel(SessionDetailModel):
    revision: str
    mode: Literal["unchanged", "append", "replace"]
    message_count: int


class SessionHistoryPage(BaseModel):
    name: str
    history: list[MessageModel]
    revision: str
    message_count: int
    has_more: bool
    before: str


class CreateSessionRequest(BaseModel):
    name: str | None = Field(default=None, max_length=MAX_SESSION_NAME_LENGTH)
    role_name: str | None = None
    route_mode: RouteMode | None = None
    channel_type: str | None = None
    channel_integration_id: str | None = None


class SetCurrentSessionRequest(BaseModel):
    name: str = Field(..., max_length=MAX_SESSION_NAME_LENGTH)


class RenameSessionRequest(BaseModel):
    name: str = Field(..., max_length=MAX_SESSION_NAME_LENGTH)


class SetSessionRoleRequest(BaseModel):
    role_name: str


class SetSessionRouteModeRequest(BaseModel):
    route_mode: RouteMode


class SetSessionChannelBindingRequest(BaseModel):
    channel_type: str = ""
    channel_integration_id: str = ""


class UpdateSessionConfigurationRequest(BaseModel):
    role_name: str = "default"
    route_mode: RouteMode = DEFAULT_ROUTE_MODE
    channel_type: str = ""
    channel_integration_id: str = ""


class ChatRequest(BaseModel):
    prompt: str = Field(..., max_length=MAX_CHAT_PROMPT_LENGTH)
    session_name: str = Field(default="default", max_length=MAX_SESSION_NAME_LENGTH)
    role_name: str | None = Field(default=None, max_length=128)
    route_mode: RouteMode | None = None
    response_language: str | None = Field(default=None, max_length=32)
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    images: list["ChatImageInput"] = Field(
        default_factory=list,
        max_length=MAX_CHAT_IMAGES,
    )
    files: list["ChatFileInput"] = Field(
        default_factory=list,
        max_length=MAX_CHAT_FILES,
    )


class ChatImageInput(BaseModel):
    attachment_id: str


class ChatFileInput(BaseModel):
    attachment_id: str


class ImageAttachmentResponse(BaseModel):
    attachment_id: str
    url: str
    preview_url: str
    content_type: str
    size_bytes: int
    width: int
    height: int
    original_filename: str = ""


class FileAttachmentResponse(BaseModel):
    attachment_id: str
    url: str
    download_url: str
    content_type: str
    size_bytes: int
    original_filename: str = ""
    workspace_path: str


class ChatResponse(BaseModel):
    session_name: str
    response: str
    response_content: str | list[dict[str, Any]] = ""
    updated_at: str
    steps: int
    compressed_summary: str = ""
    delegated: bool = False
    completed: bool = True
    job_id: str | None = None
    status: str = "completed"
    role_name: str = "default"


class ChatJobPendingApprovalModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    approval_id: str = Field(..., min_length=1, max_length=128)
    tool_name: str = Field(..., min_length=1, max_length=128)


class ChatJobResponse(BaseModel):
    job_id: str
    session_name: str
    prompt: str
    role_name: str
    status: str
    attempt: int = 1
    retry_of_job_id: str | None = None
    can_retry: bool = False
    response: str = ""
    response_content: str | list[dict[str, Any]] = ""
    error: str = ""
    steps: int = 0
    pending_user_input: dict[str, Any] | None = None
    pending_approval: ChatJobPendingApprovalModel | None = None
    created_at: str
    started_at: str
    finished_at: str = ""
    updated_at: str


class ChatJobSummaryModel(BaseModel):
    job_id: str
    session_name: str
    prompt: str
    role_name: str
    status: str
    attempt: int = 1
    retry_of_job_id: str | None = None
    can_retry: bool = False
    error: str = ""
    created_at: str
    started_at: str
    finished_at: str = ""
    updated_at: str


class ChatJobsResponse(BaseModel):
    jobs: list[ChatJobSummaryModel] = Field(default_factory=list)


class ToolApprovalModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str
    session_name: str
    job_id: str
    tool_name: str
    status: str
    required_actor_role: str
    created_at: str
    updated_at: str
    expires_at: str


class ToolApprovalsResponse(BaseModel):
    approvals: list[ToolApprovalModel] = Field(default_factory=list)


class ToolApprovalActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolApprovalContinuationRetryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acknowledge_unreceipted_continuation: Literal[True]


class ToolApprovalContinuationWarningModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["unreceipted_continuation"] = "unreceipted_continuation"
    message: str


class ToolApprovalContinuationRetryResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str
    job_id: str
    continuation_run_id: str
    step_id: Literal["continue-model"] = "continue-model"
    resolution: Literal["retry_authorized"] = "retry_authorized"
    resume_required: Literal[True] = True
    job: ChatJobResponse
    warning: ToolApprovalContinuationWarningModel


class ToolApprovalResultReconciliationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acknowledge_tool_result_is_verified: Literal[True]
    result_content: str = Field(..., min_length=1, max_length=16 * 1024)


class ToolApprovalResultReconciliationWarningModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: Literal["unreceipted_tool_result"] = "unreceipted_tool_result"
    message: str


class ToolApprovalResultReconciliationResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str
    job_id: str
    approved_tool_run_id: str
    step_id: Literal["execute-approved-tool"] = "execute-approved-tool"
    resolution: Literal["result_confirmed"] = "result_confirmed"
    resume_required: Literal[True] = True
    job: ChatJobResponse
    warning: ToolApprovalResultReconciliationWarningModel


class ChatJobTraceResponse(BaseModel):
    job_id: str
    session_name: str
    status: str
    updated_at: str
    events: list[dict[str, Any]] = Field(default_factory=list)


class CronStatusResponse(BaseModel):
    enabled: bool = False
    jobs: int = 0
    next_run_at: str | None = None


class CronJobModel(BaseModel):
    id: str
    name: str
    enabled: bool = True
    schedule: str = ""
    payload_kind: str = "agent"
    session_name: str = "default"
    next_run_at: str | None = None
    last_run_at: str | None = None
    last_status: str | None = None
    last_error: str | None = None


class CronJobsResponse(BaseModel):
    jobs: list[CronJobModel] = Field(default_factory=list)


class CronDeleteResponse(BaseModel):
    deleted: bool = True
    job_id: str


class HeartbeatConfigResponse(BaseModel):
    enabled: bool = False
    interval_seconds: int = 0
    file_path: str = ""
    content: str = ""
    has_meaningful_content: bool = False


class UpdateHeartbeatRequest(BaseModel):
    content: str = ""


class RoleSummaryModel(BaseModel):
    name: str
    editable: bool = True
    deletable: bool = True
    source_path: str | None = None


class RoleDetailModel(RoleSummaryModel):
    prompt: str = ""


class CreateRoleRequest(BaseModel):
    name: str
    prompt: str


class UpdateRoleRequest(BaseModel):
    prompt: str


class CharacterEmotionMapModel(BaseModel):
    emotion: str
    expression: str = ""
    motion: str = ""


class CharacterProfileModel(BaseModel):
    name: str
    editable: bool = True
    deletable: bool = True
    source_path: str | None = None
    prompt: str = ""
    model_profile_id: str = ""
    llm_model_id: str = ""
    voice_profile_id: str = ""
    live2d_model_id: str = ""
    default_channel_type: str = ""
    default_channel_integration_id: str = ""
    effective_model_profile_id: str = ""
    model_profile_label: str = ""
    chat_model: str = ""
    tts_voice: str = ""
    asr_model: str = ""
    live2d_selection_key: str = ""
    emotion_maps: list[CharacterEmotionMapModel] = Field(default_factory=list)


class SessionCharacterRuntimeModel(BaseModel):
    name: str
    model_profile_id: str = ""
    llm_model_id: str = ""
    voice_profile_id: str = ""
    live2d_model_id: str = ""
    default_channel_type: str = ""
    default_channel_integration_id: str = ""
    effective_model_profile_id: str = ""
    model_profile_label: str = ""
    chat_model: str = ""
    tts_voice: str = ""
    asr_model: str = ""
    live2d_selection_key: str = ""
    emotion_maps: list[CharacterEmotionMapModel] = Field(default_factory=list)


class CharacterProfilesResponse(BaseModel):
    active_model_profile_id: str = "a"
    characters: list[CharacterProfileModel] = Field(default_factory=list)
    model_profiles: list["ModelProfileModel"] = Field(default_factory=list)


class CreateCharacterProfileRequest(BaseModel):
    name: str
    prompt: str
    model_profile_id: str = ""
    llm_model_id: str = ""
    voice_profile_id: str = ""
    live2d_model_id: str = ""
    default_channel_type: str = ""
    default_channel_integration_id: str = ""
    emotion_maps: list[CharacterEmotionMapModel] = Field(default_factory=list)


class UpdateCharacterProfileRequest(BaseModel):
    name: str | None = None
    prompt: str | None = None
    model_profile_id: str | None = None
    llm_model_id: str | None = None
    voice_profile_id: str | None = None
    live2d_model_id: str | None = None
    default_channel_type: str | None = None
    default_channel_integration_id: str | None = None
    clear_model_profile_binding: bool = False
    emotion_maps: list[CharacterEmotionMapModel] | None = None


class CharacterPackageCharacterModel(BaseModel):
    name: str
    prompt: str
    model_profile_id: str = ""
    llm_model_id: str = ""
    voice_profile_id: str = ""
    live2d_model_id: str = ""
    default_channel_type: str = ""
    default_channel_integration_id: str = ""
    emotion_maps: list[CharacterEmotionMapModel] = Field(default_factory=list)


class CharacterProfilePackageModel(BaseModel):
    package_version: int = 1
    character: CharacterPackageCharacterModel
    model_profile_snapshot: dict[str, Any] = Field(default_factory=dict)


class StrictSchemaModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatModelProfileConfigModel(StrictSchemaModel):
    provider: str = "openai-compatible"
    model: str = ""
    base_url: str = ""
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    api_key_configured: bool = False
    api_key_source: str = ""


class TTSModelProfileConfigModel(StrictSchemaModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""
    voice: str = ""
    api_key_configured: bool = False
    api_key_source: str = ""


class ASRModelProfileConfigModel(StrictSchemaModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""
    language: str = ""
    api_key_configured: bool = False
    api_key_source: str = ""


class Live2DModelProfileConfigModel(StrictSchemaModel):
    selection_key: str = ""


class ModelProfileModel(StrictSchemaModel):
    profile_id: str
    label: str
    chat: ChatModelProfileConfigModel = Field(default_factory=ChatModelProfileConfigModel)
    tts: TTSModelProfileConfigModel = Field(default_factory=TTSModelProfileConfigModel)
    asr: ASRModelProfileConfigModel = Field(default_factory=ASRModelProfileConfigModel)
    live2d: Live2DModelProfileConfigModel = Field(default_factory=Live2DModelProfileConfigModel)
    updated_at: str = ""


class ModelProfilesResponse(StrictSchemaModel):
    active_profile_id: str = "a"
    role_bindings: dict[str, str] = Field(default_factory=dict)
    profiles: list[ModelProfileModel] = Field(default_factory=list)


class LLMModelAdminModel(StrictSchemaModel):
    id: str
    name: str
    provider: str = "openai-compatible"
    model: str = ""
    base_url: str = ""
    temperature: float | None = None
    max_tokens: int | None = None
    api_key_configured: bool = False
    api_key_source: str = ""
    source_model_profile_id: str = ""


class LLMModelsResponse(StrictSchemaModel):
    active_model_id: str = "a"
    models: list[LLMModelAdminModel] = Field(default_factory=list)


class SpeechModelAdminConfigModel(StrictSchemaModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""
    voice: str = ""
    language: str = ""
    api_key_configured: bool = False
    api_key_source: str = ""


class VoiceProfileAdminModel(StrictSchemaModel):
    id: str
    name: str
    tts: SpeechModelAdminConfigModel = Field(default_factory=SpeechModelAdminConfigModel)
    stt: SpeechModelAdminConfigModel = Field(default_factory=SpeechModelAdminConfigModel)
    source_model_profile_id: str = ""


class VoiceProfilesResponse(StrictSchemaModel):
    active_voice_profile_id: str = "a"
    profiles: list[VoiceProfileAdminModel] = Field(default_factory=list)


class Live2DModelAdminModel(StrictSchemaModel):
    id: str
    name: str
    selection_key: str = ""
    source_model_profile_id: str = ""
    available: bool = False
    model_name: str = ""
    model_url: str = ""


class Live2DModelsResponse(StrictSchemaModel):
    active_live2d_model_id: str = "a"
    models: list[Live2DModelAdminModel] = Field(default_factory=list)
    catalog: list[dict[str, Any]] = Field(default_factory=list)


class ChannelIntegrationAdminModel(StrictSchemaModel):
    id: str
    type: str
    name: str
    enabled: bool = False
    running: bool = False
    configured: bool = False
    mirror_to_stage: bool = False
    stage_session_name: str = ""
    selectable: bool = False
    config: dict[str, Any] = Field(default_factory=dict)


class ChannelIntegrationsResponse(StrictSchemaModel):
    integrations: list[ChannelIntegrationAdminModel] = Field(default_factory=list)


class SessionStageBackgroundTransformModel(StrictSchemaModel):
    positionX: float = 50
    positionY: float = 50
    scale: float = 100


class SessionStageBackgroundModel(StrictSchemaModel):
    key: str = "default"
    label: str = ""
    url: str = ""
    kind: str = "none"
    transform: SessionStageBackgroundTransformModel = Field(
        default_factory=SessionStageBackgroundTransformModel,
    )


class SessionStageRuntimeContextModel(StrictSchemaModel):
    background: SessionStageBackgroundModel | None = None


class SessionRuntimeContextResponse(StrictSchemaModel):
    revision: str = "ctx-00000000-00000000"
    session_name: str = "default"
    role_name: str = "default"
    route_mode: RouteMode = DEFAULT_ROUTE_MODE
    privacy_mode: bool = False
    character: SessionCharacterRuntimeModel | None = None
    llm_model: LLMModelAdminModel | None = None
    voice_profile: VoiceProfileAdminModel | None = None
    live2d_model: Live2DModelAdminModel | None = None
    channel: ChannelIntegrationAdminModel | None = None
    stage: SessionStageRuntimeContextModel | None = None


class UpdateSessionRuntimeOverridesRequest(StrictSchemaModel):
    privacy_mode: StrictBool | None = None
    role_name: str = Field(default="", max_length=128)
    route_mode: RouteMode | None = None
    model_profile_id: str = ""
    llm_model_id: str = ""
    voice_profile_id: str = ""
    live2d_model_id: str = ""
    tts: TTSModelProfileConfigModel | None = None
    asr: ASRModelProfileConfigModel | None = None
    live2d: Live2DModelProfileConfigModel | None = None
    stage: SessionStageRuntimeContextModel | None = None


class StageContextResponse(StrictSchemaModel):
    session_name: str = "default"
    role_name: str = "default"
    model_profile_id: str = ""
    model_profile_label: str = ""
    model_profile_source: str = ""


class CreateModelProfileRequest(StrictSchemaModel):
    label: str
    source_profile_id: str | None = None


class CreateRuntimeProfileRequest(StrictSchemaModel):
    name: str
    source_profile_id: str | None = None
    source_model_id: str | None = None


class SetRoleModelProfileBindingRequest(StrictSchemaModel):
    profile_id: str


class UpdateChatModelProfileConfigRequest(StrictSchemaModel):
    provider: str = "openai-compatible"
    model: str = ""
    base_url: str = ""
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    api_key: str | None = None
    clear_api_key: bool = False


class UpdateTTSModelProfileConfigRequest(StrictSchemaModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""
    voice: str = ""
    api_key: str | None = None
    clear_api_key: bool = False


class UpdateASRModelProfileConfigRequest(StrictSchemaModel):
    provider: str = ""
    model: str = ""
    base_url: str = ""
    language: str = ""
    api_key: str | None = None
    clear_api_key: bool = False


class UpdateModelProfileRequest(StrictSchemaModel):
    label: str | None = None
    chat: UpdateChatModelProfileConfigRequest | None = None
    tts: UpdateTTSModelProfileConfigRequest | None = None
    asr: UpdateASRModelProfileConfigRequest | None = None
    live2d: Live2DModelProfileConfigModel | None = None


class UpdateLLMModelRequest(StrictSchemaModel):
    name: str | None = None
    provider: str | None = None
    model: str | None = None
    base_url: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    max_tokens: int | None = Field(default=None, ge=1, le=200000)
    api_key: str | None = None
    clear_api_key: bool | None = None


class UpdateVoiceProfileRequest(StrictSchemaModel):
    name: str | None = None
    tts: UpdateTTSModelProfileConfigRequest | None = None
    stt: UpdateASRModelProfileConfigRequest | None = None


class UpdateLive2DModelRequest(StrictSchemaModel):
    name: str | None = None
    selection_key: str | None = None


class TTSRequest(BaseModel):
    text: str = Field(..., max_length=MAX_TTS_TEXT_LENGTH)
    provider: str | None = Field(default=None, max_length=64)
    voice: str | None = Field(default=None, max_length=256)
    rate: str | None = Field(default=None, max_length=32)
    volume: str | None = Field(default=None, max_length=32)
    pitch: str | None = Field(default=None, max_length=32)


class TTSVoiceModel(BaseModel):
    name: str
    short_name: str
    locale: str = ""
    gender: str = ""
    display_name: str = ""


class TTSVoicesResponse(BaseModel):
    provider: str
    voices: list[TTSVoiceModel] = Field(default_factory=list)


class WebTTSProviderModel(BaseModel):
    name: str
    label: str
    available: bool = True
    state: str = "ready"
    detail: str = ""


class WebTTSConfigModel(BaseModel):
    default_provider: str = "edge"
    default_voice: str = ""
    default_voices: dict[str, str] = Field(default_factory=dict)
    providers: list[WebTTSProviderModel] = Field(default_factory=list)


class WebSpeechProviderModel(BaseModel):
    kind: str = "asr"
    name: str = ""
    label: str = ""
    selected: bool = False
    available: bool = False
    state: str = "missing"
    detail: str = ""
    resource_directory: str = ""


class WebASRConfigModel(BaseModel):
    available: bool = False
    state: str = "missing"
    detail: str = ""
    sample_rate: int = 16000
    selected_asr_provider: str = ""
    selected_vad_provider: str = ""
    always_listen_supported: bool = False
    asr_providers: list[WebSpeechProviderModel] = Field(default_factory=list)
    vad_providers: list[WebSpeechProviderModel] = Field(default_factory=list)


class UpdateWebASRProviderRequest(BaseModel):
    provider: str = ""


class WebLive2DExpressionModel(BaseModel):
    name: str = ""
    file: str = ""
    url: str = ""
    note: str = ""


class WebLive2DMotionModel(WebLive2DExpressionModel):
    group: str = ""
    index: int = 0


class WebLive2DHotkeyModel(BaseModel):
    hotkey_key: str = ""
    hotkey_id: str = ""
    name: str = ""
    action: str = ""
    file: str = ""
    shortcut_tokens: list[str] = Field(default_factory=list)
    shortcut_label: str = ""
    target_kind: str = ""
    supported: bool = False


class UpdateWebLive2DAnnotationRequest(BaseModel):
    selection_key: str = ""
    kind: str = ""
    file: str = ""
    note: str = ""


class WebLive2DAnnotationResponse(BaseModel):
    selection_key: str = ""
    kind: str = ""
    file: str = ""
    note: str = ""


class UpdateWebLive2DHotkeyRequest(BaseModel):
    selection_key: str = ""
    hotkey_key: str = ""
    shortcut_tokens: list[str] = Field(default_factory=list)
    restore_default: bool = False


class WebLive2DHotkeyResponse(WebLive2DHotkeyModel):
    selection_key: str = ""


class WebLive2DModelOptionModel(BaseModel):
    source: str = ""
    selection_key: str = ""
    model_name: str = ""
    model_url: str = ""
    directory_name: str = ""
    lip_sync_parameter_ids: list[str] = Field(default_factory=list)
    mouth_form_parameter_id: str | None = None
    expressions: list[WebLive2DExpressionModel] = Field(default_factory=list)
    motions: list[WebLive2DMotionModel] = Field(default_factory=list)
    hotkeys: list[WebLive2DHotkeyModel] = Field(default_factory=list)
    annotations_writable: bool = False


class WebLive2DConfigModel(WebLive2DModelOptionModel):
    available: bool = False
    models: list[WebLive2DModelOptionModel] = Field(default_factory=list)


class WebStageBackgroundModel(BaseModel):
    key: str = "default"
    label: str = "不使用背景"
    url: str = ""
    kind: str = "none"


class WebStageConfigModel(BaseModel):
    default_background_key: str = "default"
    backgrounds: list[WebStageBackgroundModel] = Field(default_factory=list)


class WebRuntimeConfigModel(BaseModel):
    delegated_ack_enabled: bool = True
    shell_safety_mode: str = "workspace-write"
    file_write_enabled: bool = True
    cron_mutation_enabled: bool = True
    web_private_network_enabled: bool = False


class WebAccessContextModel(BaseModel):
    role: str = "user"
    can_access_console: bool = False
    can_manage_admin: bool = False
    can_use_agent: bool = False


class WebConfigResponse(BaseModel):
    session_name: str = "default"
    role_name: str = "default"
    route_mode: RouteMode = DEFAULT_ROUTE_MODE
    model_profile_scope: str = "default"
    model_profiles: ModelProfilesResponse = Field(default_factory=ModelProfilesResponse)
    access: WebAccessContextModel = Field(default_factory=WebAccessContextModel)
    runtime: WebRuntimeConfigModel | None = None
    live2d: WebLive2DConfigModel = Field(default_factory=WebLive2DConfigModel)
    stage: WebStageConfigModel = Field(default_factory=WebStageConfigModel)
    asr: WebASRConfigModel = Field(default_factory=WebASRConfigModel)
    tts: WebTTSConfigModel = Field(default_factory=WebTTSConfigModel)


class UpdateWebRuntimeConfigRequest(BaseModel):
    delegated_ack_enabled: bool | None = None
    shell_safety_mode: str | None = None
    file_write_enabled: bool | None = None
    cron_mutation_enabled: bool | None = None
    web_private_network_enabled: bool | None = None


class ASRTranscriptionResponse(BaseModel):
    text: str = ""
    language: str = ""
