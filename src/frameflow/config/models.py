"""Typed configuration models for FrameFlow."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .defaults import (
    DEFAULT_AUTH_DISABLED,
    DEFAULT_DATABASE_PATH,
    DEFAULT_DISPLAY_MAX_EDGE,
    DEFAULT_ENVIRONMENT,
    DEFAULT_GENERATED_PATH,
    DEFAULT_HOST,
    DEFAULT_LOG_LEVEL,
    DEFAULT_PHOTO_LIBRARY,
    DEFAULT_PORT,
    DEFAULT_SYNC_ENABLED,
    DEFAULT_SYNC_INTERVAL_SECONDS,
)


class Settings(BaseSettings):
    """Application configuration."""

    model_config = SettingsConfigDict(
        env_prefix="FRAMEFLOW_",
        env_file=".env",
        extra="ignore",
    )

    environment: str = Field(default=DEFAULT_ENVIRONMENT)
    host: str = Field(default=DEFAULT_HOST)
    port: int = Field(default=DEFAULT_PORT)

    database_path: str = Field(default=DEFAULT_DATABASE_PATH)
    photo_library: str = Field(default=DEFAULT_PHOTO_LIBRARY)
    generated_path: str = Field(default=DEFAULT_GENERATED_PATH)

    display_max_edge: int = Field(default=DEFAULT_DISPLAY_MAX_EDGE, gt=0)

    log_level: str = Field(default=DEFAULT_LOG_LEVEL)

    sync_enabled: bool = Field(default=DEFAULT_SYNC_ENABLED)
    sync_interval_seconds: int = Field(default=DEFAULT_SYNC_INTERVAL_SECONDS, gt=0)

    # ADR-0011. Plain secret strings: the display pairs are parsed by
    # loader.parse_display_tokens, never by pydantic, whose errors would echo the value.
    admin_token: SecretStr | None = Field(default=None)
    display_tokens: SecretStr | None = Field(default=None)
    auth_disabled: bool = Field(default=DEFAULT_AUTH_DISABLED)
