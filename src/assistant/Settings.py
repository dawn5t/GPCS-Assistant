"""Validated application configuration loaded at startup."""

from pathlib import Path
from typing import Literal

from pydantic import Field, HttpUrl, SecretStr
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
    turn_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    scope_confirmed: bool = False
    scope_key: str | None = None
    scope_label: str = '已授权共享数据'
    cookie_secure: bool = False
    gpcs_authorization: SecretStr | None = None
    model_protocol: Literal['openai', 'ollama'] = 'openai'
    http_limit: int = Field(default=20, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
    pages_per_kind: int = Field(default=2, ge=1)
    experiment_limit: int = Field(default=10, ge=1)
    name_search_pages: int = Field(default=2, ge=1, le=5)
    name_candidate_limit: int = Field(default=8, ge=1, le=20)
    overview_note_chars: int = Field(default=240, ge=1, le=1000)
    method_text_chars: int = Field(default=10000, ge=100, le=30000)
    response_bytes: int = Field(default=5 * 1024 * 1024, ge=1)
    evidence_chars: int = Field(default=24000, ge=1)
    gpcs_timeout: float = Field(default=15, gt=0, allow_inf_nan=False)
    model_timeout: float = Field(default=60, gt=0, allow_inf_nan=False)
    session_ttl: float = Field(default=1800, gt=0, allow_inf_nan=False)
    owner_sessions: int = Field(default=5, ge=1)
    service_sessions: int = Field(default=100, ge=1)
    history_limit: int = Field(default=6, ge=1)
    # Durable answers are independent of the six-turn RAM cache and session TTL.
    history_path: Path = Path('var/history.sqlite3')
    history_owner_conversations: int = Field(default=100, ge=1)
    history_service_conversations: int = Field(default=1000, ge=1)
    history_body_bytes: int = Field(default=128 * 1024 * 1024, ge=1)
    # Twenty turns with twenty distinct entities each, plus title checks and probe.
    history_http_limit: int = Field(default=512, ge=1)
    history_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    conversation_turns: int = Field(default=100, ge=1)

    gpcs_concurrency: int = Field(default=3, ge=1)
    model_calls: int = Field(default=2, ge=1, le=2)
    chat_reply_chars: int = Field(default=500, ge=100, le=4000)
    summary_note_items: int = Field(default=4, ge=1, le=20)
    summary_note_chars: int = Field(default=160, ge=20, le=4000)
    tool_limit: int = Field(default=6, ge=1)



    response_reserve_seconds: float = Field(default=0.25, gt=0, allow_inf_nan=False)
