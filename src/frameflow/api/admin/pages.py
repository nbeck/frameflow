# SPDX-License-Identifier: Apache-2.0
"""Page data for /admin. Builds plain rows for the templates; never passes a secret value."""

from dataclasses import dataclass

from pydantic import SecretStr

from frameflow.config import ConfigurationError, Settings, link_key, parse_display_tokens
from frameflow.config.loader import normalize_email

SET = "set"
NOT_SET = "not set"
FROM_ENV = "environment"
DEFAULT = "default"


@dataclass(frozen=True)
class SettingRow:
    label: str
    env: str
    value: str
    source: str


@dataclass(frozen=True)
class SettingGroup:
    title: str
    rows: tuple[SettingRow, ...]


def _secret_value(secret: SecretStr | None) -> str:
    """Only whether a secret is set, never its value. Blank counts as not set."""

    return SET if secret is not None and secret.get_secret_value().strip() else NOT_SET


def _display_tokens_value(settings: Settings) -> str:
    if _secret_value(settings.display_tokens) == NOT_SET:
        return NOT_SET
    try:
        return f"{SET} ({len(parse_display_tokens(settings))})"
    except ConfigurationError:
        return SET


def _admin_emails_value(settings: Settings) -> str:
    if settings.admin_emails is None or _secret_value(settings.admin_emails) == NOT_SET:
        return NOT_SET
    parts = settings.admin_emails.get_secret_value().split(",")
    count = len({normalize_email(part) for part in parts if part.strip()})
    return f"{SET} ({count})"


def settings_groups(settings: Settings) -> tuple[SettingGroup, ...]:
    """The Settings page: every setting, grouped. Secrets show only set / not set."""

    def row(label: str, field: str, value: object) -> SettingRow:
        source = FROM_ENV if field in settings.model_fields_set else DEFAULT
        return SettingRow(label, f"FRAMEFLOW_{field.upper()}", str(value), source)

    def on_off(value: bool) -> str:
        return "on" if value else "off"

    key = link_key(settings)
    return (
        SettingGroup(
            "Server",
            (
                row("Environment", "environment", settings.environment),
                row("Host", "host", settings.host),
                row("Port", "port", settings.port),
                row("Log level", "log_level", settings.log_level),
                row("Database", "database_path", settings.database_path),
                row("Generated images", "generated_path", settings.generated_path),
            ),
        ),
        SettingGroup(
            "Display",
            (
                row("Longest edge (px)", "display_max_edge", settings.display_max_edge),
                row("Repeat window (s)", "display_repeat_seconds", settings.display_repeat_seconds),
            ),
        ),
        SettingGroup(
            "Sync",
            (
                row("Photo library", "photo_library", settings.photo_library),
                row("Sync", "sync_enabled", on_off(settings.sync_enabled)),
                row("Sync interval (s)", "sync_interval_seconds", settings.sync_interval_seconds),
            ),
        ),
        SettingGroup(
            "Reference libraries",
            (
                row(
                    "Reference sync",
                    "reference_sync_enabled",
                    on_off(settings.reference_sync_enabled),
                ),
                row(
                    "Reference sync interval (s)",
                    "reference_sync_interval_seconds",
                    settings.reference_sync_interval_seconds,
                ),
                row(
                    "Max reference libraries",
                    "max_reference_libraries",
                    settings.max_reference_libraries,
                ),
                row(
                    "Cache per library (MB)",
                    "reference_cache_max_mb",
                    settings.reference_cache_max_mb,
                ),
                row(
                    "Apple requests per library per hour",
                    "apple_budget_per_library_per_hour",
                    settings.apple_budget_per_library_per_hour,
                ),
                row(
                    "Apple requests per hour",
                    "apple_budget_per_hour",
                    settings.apple_budget_per_hour,
                ),
            ),
        ),
        SettingGroup(
            "Security",
            (
                row("Admin token", "admin_token", _secret_value(settings.admin_token)),
                row("Display tokens", "display_tokens", _display_tokens_value(settings)),
                row("Link key", "link_key", SET if key is not None else NOT_SET),
                row("Auth disabled", "auth_disabled", "yes" if settings.auth_disabled else "no"),
            ),
        ),
        SettingGroup(
            "Admin page",
            (
                row(
                    "Access team domain",
                    "access_team_domain",
                    _secret_value(settings.access_team_domain),
                ),
                row("Access AUD tag", "access_aud", _secret_value(settings.access_aud)),
                row("Admin emails", "admin_emails", _admin_emails_value(settings)),
            ),
        ),
    )
