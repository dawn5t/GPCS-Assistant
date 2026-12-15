"""Validated application configuration loaded at startup."""

from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GPCS_ASSISTANT_",
        env_file=".env",
        env_file_encoding="utf-8-sig",
        env_ignore_empty=True,
        hide_input_in_errors=True,
    )

    access_mode: Literal["shared", "authenticated"] | None = None
    gpcs_url: HttpUrl | None = None
    model_url: HttpUrl | None = None
    model_name: str | None = None
    model_api_key: SecretStr | None = None
    model_deepseek_api_key: SecretStr | None = None
    model_opencode_go_api_key: SecretStr | None = None
    model_provider: Literal['local', 'deepseek', 'openrouter', 'opencode_go'] | None = None
    local_model_plan_tokens: int | None = Field(default=None, gt=0)
    local_model_summary_tokens: int | None = Field(default=None, gt=0)
    turn_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    scope_confirmed: bool = False
    scope_key: str | None = None
    scope_label: str = '已授权共享数据'
    cookie_secure: bool = False
    gpcs_authorization: SecretStr | None = None
    model_protocol: Literal['openai', 'ollama'] = 'openai'
    http_limit: int = Field(default=20, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
    association_page_size: int = Field(default=50, ge=1, le=50)
    association_pages_per_turn: int = Field(default=3, ge=1, le=3)
    source_batch_size: int = Field(default=50, ge=1, le=50)
    pages_per_kind: int = Field(default=2, ge=1)
    experiment_limit: int = Field(default=10, ge=1)
    name_search_pages: int = Field(default=2, ge=1, le=5)
    name_candidate_limit: int = Field(default=8, ge=1, le=20)
    overview_note_chars: int = Field(default=240, ge=1, le=1000)
    host_context_limit: int = Field(default=8, ge=1, le=20)
    discovery_http_limit: int = Field(default=10, ge=1, le=20)
    visible_text_chars: int = Field(default=10000, ge=100, le=30000)
    method_text_chars: int = Field(default=10000, ge=100, le=30000)
    response_bytes: int = Field(default=5 * 1024 * 1024, ge=1)
    evidence_chars: int = Field(default=24000, ge=1)
    gpcs_timeout: float = Field(default=15, gt=0, allow_inf_nan=False)
    model_timeout: float = Field(default=60, gt=0, allow_inf_nan=False)
    session_ttl: float = Field(default=1800, gt=0, allow_inf_nan=False)
    continuation_state_bytes: int = Field(default=1024 * 1024, ge=1)
    owner_sessions: int = Field(default=5, ge=1)
    service_sessions: int = Field(default=100, ge=1)
    history_limit: int = Field(default=6, ge=1)
    # Durable answers are independent of the six-turn RAM cache and session TTL.
    history_path: Path = Path('var/history.sqlite3')
    history_owner_conversations: int = Field(default=100, ge=1)
    history_service_conversations: int = Field(default=1000, ge=1)
    history_body_bytes: int = Field(default=128 * 1024 * 1024, ge=1)
    # UTF-8 byte cap for a single persisted v2 session state snapshot in SQLite;
    # overflow trims recent_turns, last_executed_task, then origin_question before falling back to rebuild.
    history_state_bytes: int = Field(default=65536, ge=4096)
    # Twenty turns with twenty distinct entities each, plus title checks and probe.
    history_http_limit: int = Field(default=512, ge=1)
    history_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    conversation_turns: int = Field(default=100, ge=1)

    gpcs_concurrency: int = Field(default=3, ge=1)
    # Legacy orchestrator per-turn model call limit; v2 uses effective_model_calls().
    model_calls: int = Field(default=2, ge=1, le=2)
    query_orchestrator_mode: Literal['legacy', 'v2'] = 'v2'
    max_agent_steps: int = Field(default=3, ge=1, le=3)
    # Optional explicit cap for v2 turns; defaults to 4 via effective_model_calls()
    # while planning steps remain capped by max_agent_steps (3), reserving the 4th
    # call strictly for optional measurements summarization.
    max_model_calls: int | None = Field(default=None, ge=1, le=4)
    dynamic_context_chars: int = Field(default=4096, ge=512, le=32768)
    chat_reply_chars: int = Field(default=500, ge=100, le=4000)
    tool_limit: int = Field(default=6, ge=1)
    # Deprecated input compatibility for existing .env files; deterministic
    # association replies no longer consume either generated-note limit.
    summary_note_items: int = Field(default=4, ge=1, le=20, deprecated=True)
    summary_note_chars: int = Field(default=160, ge=20, le=4000, deprecated=True)

    response_reserve_seconds: float = Field(default=0.25, gt=0, allow_inf_nan=False)

    # Opt-in isolated registration. Query settings confer no write access.
    upload_profile: Path | None = None
    upload_entry_types: tuple[Literal['method', 'part', 'context'], ...] = ()
    upload_part_name_approvals: Path | None = None
    upload_url: HttpUrl | None = None
    upload_authorization: SecretStr | None = None
    upload_token: SecretStr | None = None
    upload_origin: HttpUrl | None = None
    upload_directory: Path | None = None
    upload_target_key: str = Field(default='isolated-preview', pattern=r'^[A-Za-z0-9_-]{1,80}$')
    upload_target_label: str | None = Field(default=None, min_length=1, max_length=100)
    upload_operator_key: str = Field(default='operator', pattern=r'^[A-Za-z0-9_-]{1,80}$')
    upload_max_bytes: int = Field(default=1024 * 1024, ge=1024, le=5 * 1024 * 1024)
    upload_unpacked_bytes: int = Field(default=16 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    upload_rows: int = Field(default=512, ge=1, le=2500)
    upload_objects: int = Field(default=32, ge=1, le=100)
    upload_catalog_pages: int = Field(default=50, ge=1, le=100)
    upload_deadline: float = Field(default=25, gt=0, le=35, allow_inf_nan=False)
    upload_batch_enabled: bool = False
    upload_batch_model: bool = False
    upload_batch_files: int = Field(default=64, ge=1, le=128)
    upload_batch_bytes: int = Field(default=24 * 1024 * 1024, ge=1024, le=128 * 1024 * 1024)
    upload_batch_parallelism: int = Field(default=4, ge=1, le=8)
    # Bound the natural-language input accepted by the draft suggestion endpoint.
    upload_draft_instruction_chars: int = Field(default=2000, ge=1, le=4000)

    @model_validator(mode='after')
    def validate_upload_preview(self):
        if len(self.upload_entry_types) != len(set(self.upload_entry_types)):
            raise ValueError('Upload entry types must be unique.')
        if self.upload_batch_enabled and (self.upload_profile is None or self.upload_batch_bytes < self.upload_max_bytes):
            raise ValueError('Batch upload needs an experiment profile and enough space for one permitted file.')
        if self.upload_profile is None and not self.upload_entry_types:
            return self
        if not all((self.upload_url, self.upload_token, self.upload_origin, self.upload_directory)):
            raise ValueError('Enabled uploads need the fixed target, trusted proxy token, origin and receipt directory.')
        if (self.upload_url.host not in ('127.0.0.1', '[::1]')
                or self.upload_origin.host not in ('127.0.0.1', '[::1]')):
            raise ValueError('The v1 upload preview requires loopback origins.')
        if (self.upload_origin.path not in ('', '/')
                or self.upload_origin.username or self.upload_origin.password
                or self.upload_origin.query or self.upload_origin.fragment
                or self.upload_url.username or self.upload_url.password
                or self.upload_url.query or self.upload_url.fragment):
            raise ValueError('Upload target or origin contains unsupported URL components.')
        if len(self.upload_token.get_secret_value()) < 32:
            raise ValueError('The trusted upload proxy token must have at least 32 characters.')
        return self

    @model_validator(mode='after')
    def resolve_model_provider(self):
        if self.model_provider is None:
            return self
        if self.model_provider == 'local':
            if not self.model_url or not self.model_name:
                raise ValueError('Local model requires an explicit URL and model name.')
            return self
        if self.model_protocol != 'openai':
            raise ValueError('External model providers require the openai protocol.')
        if self.model_provider == 'deepseek':
            base = 'https://api.deepseek.com'
            allowed = {base, base + '/v1'}
            model = 'deepseek-flash'
            credential = self.model_deepseek_api_key
        elif self.model_provider == 'openrouter':
            base = 'https://openrouter.ai/api/v1'
            allowed = {base}
            model = 'deepseek/deepseek-v4.1-flash-1017'
            credential = self.model_api_key
        else:
            base = 'https://opencode.ai/inference/go/openai/v1'
            allowed = {base, 'https://opencode.ai/zen/go/v1'}
            model = 'deepseek-v4.1-flash'
            credential = self.model_opencode_go_api_key
        if self.model_url and str(self.model_url).rstrip('/') not in allowed:
            raise ValueError('Model URL does not match the selected provider.')
        if not credential or not credential.get_secret_value().strip():
            raise ValueError('The selected model provider requires its own API key.')
        self.model_url = self.model_url or HttpUrl(base)
        self.model_name = self.model_name or model
        return self

    def effective_model_calls(self) -> int:
        """
        Return the total per-turn model call cap for the active orchestrator mode.
        Legacy keeps model_calls (default 2); v2 defaults to 4 when max_model_calls
        is unset so optional measurements summaries are not starved after retries.
        """
        if self.query_orchestrator_mode == 'v2':
            return self.max_model_calls if self.max_model_calls is not None else 4
        return self.model_calls
