from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)

from tavern.character.editor_config import CardAuthorConfig
from tavern.core.cache_policy import CacheSettings
from tavern.core.kemini import KeminiConfig
from tavern.core.message_adapter import MessageAdapterConfig
from tavern.core.prompts import (
    DEFAULT_PREFERENCE_PROMPT,
    DEFAULT_PROBE_MARKER_PROMPT,
    DEFAULT_PROBE_PROMPT,
    DEFAULT_REGENERATE_PROMPT,
)
from tavern.core.update_policy import Policy
from tavern.search.retrieval_config import (
    DEFAULT_CONTEXT_TOKENS,
    DEFAULT_REPLY_TOKENS,
    LocalModels,
    ModelProfile,
    Network,
    Provider,
    RetrievalSettings,
    api_root,
)
from tavern.story.config import STORY_PROMPT, StoryConfig
from tavern.web.config import WebConfig

ReasoningEffort = Literal["default", "none", "minimal", "low", "medium", "high", "xhigh", "max"]


class PreferencePreset(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1)

    @field_validator("id", "name", "content")
    @classmethod
    def nonempty(cls, value):
        if not value.strip():
            raise ValueError("常用偏好的标识、名称和内容不能为空")
        return value


class Settings(BaseModel):
    """Operation-local runtime configuration (persist SettingsDocument instead)."""

    _settings_source: Any = PrivateAttr(default=None)
    _settings_channel: str = PrivateAttr(default="standard")
    _adapter_loader: Any = PrivateAttr(default=None)
    _image_loader: Any = PrivateAttr(default=None)
    _context_meter: Any = PrivateAttr(default=None)
    _context_generation: str = PrivateAttr(default="")
    # Some models only support native outlines. Keep their origin stable
    # when plot planning is off. Standalone providers have no session.
    _story_plot_enabled: bool | None = PrivateAttr(default=None)
    _data_root: Any = PrivateAttr(default=None)
    _adapter_lane: str = PrivateAttr(default="story")
    _chatgpt: Any = PrivateAttr(default=None)
    _auth_generation: str = PrivateAttr(default="")
    _auth_generations: dict[str, str] = PrivateAttr(default_factory=dict)
    channel_origin: Literal["standard", "chatgpt"] | None = None
    context_strategy: Literal["new_context", "openai_compact"] = "new_context"
    compact_auto: bool = True
    providers: list[Provider] = Field(default_factory=lambda: [Provider(id="default")])
    card_author: ModelProfile | None = None
    advisor: ModelProfile | None = None
    novel_research: ModelProfile | None = None
    card_author_config: CardAuthorConfig = Field(default_factory=CardAuthorConfig)
    preference_presets: list[PreferencePreset] = Field(default_factory=list)
    story: ModelProfile | None = None
    story_config: StoryConfig = Field(default_factory=StoryConfig)
    story_system_prompt: str = STORY_PROMPT
    retrieval: RetrievalSettings = Field(default_factory=RetrievalSettings)
    local_models: LocalModels = Field(default_factory=LocalModels)
    network: Network = Field(default_factory=Network)
    web: WebConfig = Field(default_factory=WebConfig)
    send_shortcut: Literal["enter", "ctrl_enter", "shift_enter", "button_only"] = "ctrl_enter"
    debug_failed_requests: bool = Field(default=False, strict=True)
    debug_story_prefix: bool = Field(default=False, strict=True)
    openai_text_tools: bool = Field(default=False, strict=True)
    kemini: KeminiConfig = Field(default_factory=KeminiConfig)
    model_request_mode: Literal["auto", "stream", "non_stream"] = "auto"

    def for_role(self, role="story"):
        profile = getattr(self, role)
        if profile is None:
            return self.model_copy(deep=True)
        provider = next((p for p in self.providers if p.id == profile.provider_id), None)
        if provider is None and not profile.provider_id and not profile.model:
            return self.model_copy(
                deep=True,
                update={
                    "model": "",
                    "api_key": "",
                    "channel_origin": None if role == "card_author" else self.channel_origin,
                },
            )
        if provider is None:
            raise ValueError("所选模型引用了不存在的提供商")
        result = self.model_copy(
            deep=True,
            update={
                **profile.model_dump(exclude={"provider_id", "provider_connections"}),
                "cache": profile.cache.model_copy(deep=True),
                "message_adapter": profile.message_adapter.model_copy(deep=True),
                "base_url": api_root(provider.base_url, profile.api_mode, profile.api_path),
                "api_key": provider.api_key,
                "proxy": self.network.proxy,
                "use_proxy": self.network.api_proxy and provider.use_proxy,
                "auth_mode": provider.auth_mode,
                "chatgpt_account_id": provider.chatgpt_account_id,
            },
        )
        if provider.auth_mode == "openai_api_key":
            result.base_url = api_root(provider.base_url, "responses", "v1")
            result.api_mode, result.api_path = "responses", "v1"
        if provider.auth_mode == "chatgpt_subscription":
            result.base_url, result.api_mode, result.api_path = "https://api.openai.com/v1", "responses", "v1"
            result.api_key = ""
            result._auth_generation = (
                self._auth_generations[provider.chatgpt_account_id]
                if provider.chatgpt_account_id in self._auth_generations
                else self._chatgpt.generation(provider.chatgpt_account_id)
                if self._chatgpt
                else ""
            )
        if role == "card_author":
            result.channel_origin = None
        result._adapter_lane = role
        return result

    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    tokenizer: Literal["auto", "o200k_base", "cl100k_base"] = "auto"
    api_key: str = Field(default="", exclude=True)
    auth_mode: Literal["api_key", "chatgpt_subscription", "openai_api_key"] = "api_key"
    chatgpt_account_id: str | None = None
    preference_prompt: str = DEFAULT_PREFERENCE_PROMPT
    regenerate_prompt: str = DEFAULT_REGENERATE_PROMPT
    probe_system_prompt: str = DEFAULT_PROBE_PROMPT
    probe_marker_prompt: str = DEFAULT_PROBE_MARKER_PROMPT
    lore_recursive: bool = Field(default=True, strict=True)
    lore_recursion_depth: int = Field(default=1, ge=0, le=16, strict=True)
    lore_max_entries: int = Field(default=5, ge=1, le=1000, strict=True)
    lore_preview_chars: int = Field(default=120, ge=1, le=2_000_000, strict=True)
    # Constant lore has a title line; dynamic injections use the optional title field.
    lore_injection_title: bool = Field(default=True, strict=True)
    # Legacy setting retained for stored profiles; selected entries are always complete.
    lore_max_chars: int = Field(default=3000, ge=1, le=2000000, strict=True)
    proxy: str = ""
    use_proxy: bool = False
    api_mode: Literal["chat_completions", "responses", "anthropic", "gemini"] = "chat_completions"
    message_adapter: MessageAdapterConfig = Field(default_factory=MessageAdapterConfig)
    api_path: str | None = None
    cache: CacheSettings = Field(default_factory=CacheSettings)
    cache_scope: str = ""
    cache_window: str = ""
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    top_k: int | None = Field(default=None, ge=0)
    frequency_penalty: float | None = Field(default=None, ge=-2, le=2)
    presence_penalty: float | None = Field(default=None, ge=-2, le=2)
    prompt_cache_key: str | None = Field(default=None, max_length=256)
    prompt_cache_mode: Literal["default", "no_write", "instructions"] = "default"
    prompt_cache_retention: Literal["default", "in_memory", "24h"] = "default"
    context_tokens: int = Field(default=DEFAULT_CONTEXT_TOKENS, ge=2048, le=2000000, strict=True)
    reply_tokens: int = Field(default=DEFAULT_REPLY_TOKENS, ge=128, le=65536, strict=True)
    policy: Policy = "automatic"
    capability: Literal["unknown", "accepted", "unsupported"] = "unknown"
    capability_key: str = ""
    reasoning_effort: ReasoningEffort = "default"
    reasoning_format: Literal["reasoning_effort", "reasoning"] = "reasoning_effort"
    log_retention_days: int = Field(default=14, ge=1, le=365, strict=True)
    log_max_mib: int = Field(default=512, ge=1, le=16384, strict=True)
    retrieval_cache_max_mib: int = Field(default=256, ge=1, le=16384, strict=True)

    @model_validator(mode="after")
    def validate_linked_settings(self):
        if len({p.id for p in self.providers}) != len(self.providers) or not self.providers:
            raise ValueError("提供商不能为空或重复")
        for profile in (self.card_author, self.story):
            if (
                profile
                and (profile.provider_id or profile.model)
                and profile.provider_id not in {p.id for p in self.providers}
            ):
                raise ValueError("所选模型引用了不存在的提供商")
        if self.context_tokens <= self.reply_tokens + 2048:
            raise ValueError("模型上下文窗口必须大于单次输出上限加 2048 tokens 的安全余量")
        return self


def unique_worldbooks(value):
    if len(set(value)) != len(value):
        raise ValueError("世界书不能重复选择")
    return value


WorldbookIds = Annotated[list[str], Field(max_length=100), AfterValidator(unique_worldbooks)]


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    card_id: str
    channel_origin: Literal["standard", "chatgpt"] | None = None
    kemini: bool = False
    greeting: int = 0
    persona: str = "用户"
    policy: Policy | None = None
    persona_id: str | None = None
    # Library worldbooks copied into the new conversation card, in mount order.
    worldbook_ids: WorldbookIds = Field(default_factory=list)


class OpeningEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    text: str


class TurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = ""
    # Out-of-character text for a new input or a replaced latest input; plain
    # regeneration reuses the stored message's value.
    ooc: str = ""
    operation_id: str = Field(min_length=1, max_length=100)
    expected_revision: int
    mode: Literal["send", "regenerate"] = "send"
    message_id: str | None = None
    allow_content_edit: bool = False
    update_variables: bool = False
    reasoning_effort: ReasoningEffort | None = None
    regenerate_note: str = ""
    regenerate_include_reply: bool = False
    replacement_text: str | None = None
    resume_turn_id: str | None = None
    write_ending: bool = Field(default=False, strict=True)

    @field_validator("ooc")
    @classmethod
    def strip_ooc(cls, value):
        return value.strip()

    @model_validator(mode="after")
    def validate_replacement(self):
        if self.replacement_text is not None:
            if self.mode != "regenerate":
                raise ValueError("替换用户输入只能用于本轮重生成")
            if not self.replacement_text.strip() and not self.ooc:
                raise ValueError("消息不能为空")
        elif self.ooc and self.mode == "regenerate":
            raise ValueError("场外发言只能随新输入或修改后的输入提交")
        return self


class LoreInjectionRemoval(BaseModel):
    expected_revision: int


class RevisionRequest(BaseModel):
    expected_revision: int
    head: str | None


class SessionFork(BaseModel):
    confirm_novel: bool = False
    expected_revision: int
    message_id: str


class SessionTitle(BaseModel):
    expected_revision: int
    title: str = Field(min_length=1, max_length=100)


class SessionCacheBreakpoint(BaseModel):
    expected_revision: int
    automatic: bool
    message_id: str | None = None
    follow_interval: int | None = Field(default=None, ge=1, strict=True)
    reply_offset: int | None = Field(default=None, ge=1, strict=True)


class ContentEdit(BaseModel):
    document: dict[str, Any]
    expected_revision: int | None = Field(default=None, ge=0)
    operation_id: str | None = Field(default=None, max_length=100)


class CardSync(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=100_000)
    card_revision: int = Field(ge=0)
    expected_revision: int = Field(ge=0)
    operation_id: str | None = Field(default=None, max_length=100)


class CardAuthorCreate(BaseModel):
    document: dict[str, Any] | None = None
    expected_revision: int = Field(ge=0)


class CardAuthorModelOptions(BaseModel):
    model: str | None = Field(default=None, min_length=1, max_length=200)
    reasoning_effort: ReasoningEffort | None = None
    target_refs: list[str] = Field(default_factory=list)
    skill: Literal["adapt", "status-display"] | None = None
    persona_access: Literal["off", "read", "create", "update", "write"] = "off"

    @field_validator("model")
    @classmethod
    def nonblank_model(cls, value):
        if value is not None and not value.strip():
            raise ValueError("模型名称不能为空白")
        return value.strip() if value is not None else None


class CardAuthorRequest(CardAuthorModelOptions):
    text: str = ""
    operation_id: str = Field(min_length=1, max_length=100)
    expected_revision: int = Field(ge=0)
    adapt: bool = False
    resume_run_id: str | None = None


class CardAuthorRevision(BaseModel):
    expected_revision: int = Field(ge=0)


class CardAuthorSave(CardAuthorRevision):
    mode: Literal["overwrite", "copy"]
    operation_id: str = Field(min_length=1, max_length=100)


class SessionOptions(BaseModel):
    expected_revision: int
    policy: Policy | None = None
    persona: str = "用户"
    persona_data: dict[str, Any] = Field(default_factory=dict)
    turn_preference: str = ""
    update_variables: bool = False


class CardScriptPermission(BaseModel):
    enabled: bool = Field(strict=True)
    expected_revision: int | None = Field(default=None, ge=0)


class SessionScriptPermission(CardScriptPermission):
    expected_revision: int = Field(ge=0)


class TurnReview(BaseModel):
    accept: bool = Field(strict=True)


class PersonaEdit(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""
    expected_version: int = 0


class WorldbookEdit(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    book: dict[str, Any]
    expected_revision: int = Field(default=0, ge=0)

    @field_validator("name")
    @classmethod
    def nonblank_name(cls, value):
        if not value.strip():
            raise ValueError("世界书名称不能为空白")
        return value.strip()


class CardDefaultsEdit(BaseModel):
    persona_id: str | None = None
    worldbook_ids: WorldbookIds = Field(default_factory=list)
    expected_version: int = Field(default=0, ge=0)


class SessionWorldbooks(BaseModel):
    worldbook_ids: WorldbookIds = Field(default_factory=list)
    reload: WorldbookIds = Field(default_factory=list)
    expected_revision: int = Field(ge=0)
    operation_id: str | None = Field(default=None, max_length=100)
