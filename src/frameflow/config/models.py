"""Typed configuration models for FrameFlow."""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .defaults import (
    DEFAULT_APPLE_BUDGET_PER_HOUR,
    DEFAULT_APPLE_BUDGET_PER_LIBRARY_PER_HOUR,
    DEFAULT_AUTH_DISABLED,
    DEFAULT_DATABASE_PATH,
    DEFAULT_DISPLAY_MAX_EDGE,
    DEFAULT_DISPLAY_REPEAT_SECONDS,
    DEFAULT_ENVIRONMENT,
    DEFAULT_GENERATED_PATH,
    DEFAULT_HOST,
    DEFAULT_LOG_LEVEL,
    DEFAULT_MAX_REFERENCE_LIBRARIES,
    DEFAULT_PHOTO_LIBRARY,
    DEFAULT_PORT,
    DEFAULT_REFERENCE_CACHE_MAX_MB,
    DEFAULT_REFERENCE_SYNC_ENABLED,
    DEFAULT_REFERENCE_SYNC_INTERVAL_SECONDS,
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
    display_repeat_seconds: int = Field(default=DEFAULT_DISPLAY_REPEAT_SECONDS, ge=0)

    log_level: str = Field(default=DEFAULT_LOG_LEVEL)

    sync_enabled: bool = Field(default=DEFAULT_SYNC_ENABLED)
    sync_interval_seconds: int = Field(default=DEFAULT_SYNC_INTERVAL_SECONDS, gt=0)

    # ADR-0011. Plain secret strings: the display pairs are parsed by
    # loader.parse_display_tokens, never by pydantic, whose errors would echo the value.
    admin_token: SecretStr | None = Field(default=None)
    display_tokens: SecretStr | None = Field(default=None)
    auth_disabled: bool = Field(default=DEFAULT_AUTH_DISABLED)

    # ADR-0014. Decoded only by frameflow.security.link_crypto.decode_link_key, never by
    # pydantic, whose errors would echo the value.
    link_key: SecretStr | None = Field(default=None)
    max_reference_libraries: int = Field(default=DEFAULT_MAX_REFERENCE_LIBRARIES, ge=0)

    # RM5c. Off by default: with it off, no Apple call is ever made. The interval minimum is
    # checked by loader.validate_reference_sync_settings, not by pydantic (whose error would
    # echo the value).
    reference_sync_enabled: bool = Field(default=DEFAULT_REFERENCE_SYNC_ENABLED)
    reference_sync_interval_seconds: int = Field(default=DEFAULT_REFERENCE_SYNC_INTERVAL_SECONDS)

    # ADR-0014, RM7a. Apple requests per sliding hour, per library and overall; at least 1,
    # checked by loader.validate_reference_budget_settings.
    apple_budget_per_library_per_hour: int = Field(
        default=DEFAULT_APPLE_BUDGET_PER_LIBRARY_PER_HOUR
    )
    apple_budget_per_hour: int = Field(default=DEFAULT_APPLE_BUDGET_PER_HOUR)

    # ADR-0014, RM6b. Megabytes per reference library; must be greater than 0.
    reference_cache_max_mb: int = Field(default=DEFAULT_REFERENCE_CACHE_MAX_MB, gt=0)

    # ADR-0015. Parsed only by loader.admin_page_settings, never by pydantic. A missing or
    # malformed value turns /admin off (404); it never stops startup.
    access_team_domain: SecretStr | None = Field(default=None)
    access_aud: SecretStr | None = Field(default=None)
    admin_emails: SecretStr | None = Field(default=None)

    # ADR-0015, AD2b. Where display URLs shown on /admin and printed by the CLI point, for
    # example https://frame.example.test. Parsed by loader.public_base_url; malformed is
    # treated as unset (one WARNING at startup), never fatal.
    public_base_url: str | None = Field(default=None)
