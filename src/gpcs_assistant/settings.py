"""Validated application configuration loaded at startup."""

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
