"""Configuration loading utilities."""

import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import SecretStr

from .defaults import MIN_APPLE_BUDGET, MIN_REFERENCE_SYNC_INTERVAL_SECONDS
from .exceptions import ConfigurationError
from .models import Settings

# ADR-0011. The display ID pattern matches the display route's path pattern.
DISPLAY_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,}$")
_TOKEN_RULE = "at least 32 characters from A-Z, a-z, 0-9, '-' and '_'"  # noqa: S105 (help text)


def load_settings() -> Settings:
    """Load FrameFlow configuration from environment and .env file."""

    return Settings()


def admin_token(settings: Settings) -> str | None:
    """Return the configured admin token, treating an empty value as unset."""

    if settings.admin_token is None:
        return None
    return settings.admin_token.get_secret_value().strip() or None


def parse_display_tokens(settings: Settings) -> dict[str, str]:
    """Parse FRAMEFLOW_DISPLAY_TOKENS (comma-separated display_id=token pairs).

    Error messages name the display ID or the pair position, never a token value.
    """

    raw = settings.display_tokens.get_secret_value() if settings.display_tokens else ""
    tokens: dict[str, str] = {}
    for position, item in enumerate(raw.split(","), start=1):
        item = item.strip()
        if not item:
            continue
        display_id, separator, token = item.partition("=")
        display_id, token = display_id.strip(), token.strip()
        if not separator:
            raise ConfigurationError(
                f"FRAMEFLOW_DISPLAY_TOKENS entry {position} is not a display_id=token pair"
            )
        if not DISPLAY_ID_PATTERN.match(display_id):
            raise ConfigurationError(
                f"FRAMEFLOW_DISPLAY_TOKENS entry {position} has an invalid display_id "
                "(letters, digits, '-' and '_', 1-64 characters)"
            )
        if display_id in tokens:
            raise ConfigurationError(
                f"FRAMEFLOW_DISPLAY_TOKENS lists display_id {display_id} more than once"
            )
        if not TOKEN_PATTERN.match(token):
            raise ConfigurationError(
                f"FRAMEFLOW_DISPLAY_TOKENS token for {display_id} must be {_TOKEN_RULE}"
            )
        if token in tokens.values():
            raise ConfigurationError(
                f"FRAMEFLOW_DISPLAY_TOKENS token for {display_id} "
                "is already used by another display"
            )
        tokens[display_id] = token
    return tokens


def validate_auth_settings(settings: Settings) -> None:
    """Raise ConfigurationError if the authentication settings are unusable (ADR-0011)."""

    admin = admin_token(settings)
    displays = parse_display_tokens(settings)

    if settings.auth_disabled:
        if admin is not None or displays:
            raise ConfigurationError(
                "FRAMEFLOW_AUTH_DISABLED=true cannot be combined with "
                "FRAMEFLOW_ADMIN_TOKEN or FRAMEFLOW_DISPLAY_TOKENS"
            )
        return

    if admin is None:
        raise ConfigurationError(
            "FRAMEFLOW_ADMIN_TOKEN is required (or set FRAMEFLOW_AUTH_DISABLED=true)"
        )
    if not TOKEN_PATTERN.match(admin):
        raise ConfigurationError(f"FRAMEFLOW_ADMIN_TOKEN must be {_TOKEN_RULE}")
    if admin in displays.values():
        raise ConfigurationError("FRAMEFLOW_ADMIN_TOKEN must not also be a display token")


def link_key(settings: Settings) -> SecretStr | None:
    """Return FRAMEFLOW_LINK_KEY, treating an empty value as unset."""

    if settings.link_key is None or not settings.link_key.get_secret_value().strip():
        return None
    return settings.link_key


def validate_link_key_setting(settings: Settings) -> None:
    """Raise ConfigurationError if FRAMEFLOW_LINK_KEY is set but malformed (ADR-0014).

    A malformed key is fatal even with no reference library, so a typo shows up on the next
    restart rather than at the first library add.
    """

    # Imported here: frameflow.security imports frameflow.config.
    from frameflow.security.link_crypto import decode_link_key

    key = link_key(settings)
    if key is not None:
        decode_link_key(key)


def validate_reference_sync_settings(settings: Settings) -> None:
    """Raise ConfigurationError if FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS is too low.

    Checked even with the worker off, so a typo shows up before it is turned on. The message
    names the setting and the minimum, never the configured value.
    """

    if settings.reference_sync_interval_seconds < MIN_REFERENCE_SYNC_INTERVAL_SECONDS:
        raise ConfigurationError(
            "FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS must be at least "
            f"{MIN_REFERENCE_SYNC_INTERVAL_SECONDS}"
        )


def validate_reference_budget_settings(settings: Settings) -> None:
    """Raise ConfigurationError if an Apple request budget is below 1.

    The message names the setting and the minimum, never the configured value.
    """

    for name, value in (
        ("FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR", settings.apple_budget_per_library_per_hour),
        ("FRAMEFLOW_APPLE_BUDGET_PER_HOUR", settings.apple_budget_per_hour),
    ):
        if value < MIN_APPLE_BUDGET:
            raise ConfigurationError(f"{name} must be at least {MIN_APPLE_BUDGET}")


# --- Admin page (ADR-0015) ----------------------------------------------------------------

ACCESS_TEAM_DOMAIN = "FRAMEFLOW_ACCESS_TEAM_DOMAIN"
ACCESS_AUD = "FRAMEFLOW_ACCESS_AUD"
ADMIN_EMAILS = "FRAMEFLOW_ADMIN_EMAILS"
_AUD_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_EMAIL_PATTERN = re.compile(r"^[^@\s,]+@[^@\s,]+$")


@dataclass(frozen=True)
class AdminPageSettings:
    """Parsed Access settings. Values stay out of repr, so a log line cannot print them."""

    issuer: str = field(repr=False)
    certs_url: str = field(repr=False)
    audience: str = field(repr=False)
    emails: frozenset[str] = field(repr=False)


@dataclass(frozen=True)
class AdminPageDecision:
    """Whether /admin is on. When it is off, reason names settings only, never a value."""

    settings: AdminPageSettings | None
    reason: str
    malformed: bool = False


def _raw(value: SecretStr | None) -> str:
    return value.get_secret_value().strip() if value is not None else ""


def normalize_email(email: str) -> str:
    """The admin email rule: the whole address compared case-insensitively, nothing else."""

    return email.strip().casefold()


def _team_issuer(domain: str) -> str | None:
    """Return https://host for a bare HTTPS origin (one trailing / allowed), else None."""

    try:
        parts = urlsplit(domain)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname or port is not None:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/"):
        return None
    return f"https://{parts.hostname}"


def admin_page_settings(settings: Settings) -> AdminPageDecision:
    """Decide whether /admin is on (ADR-0015, amended in AD1).

    Missing or malformed settings turn the page off; they never stop startup, so a typo in
    an admin setting cannot take the displays down.
    """

    domain, aud, emails = (
        _raw(settings.access_team_domain),
        _raw(settings.access_aud),
        _raw(settings.admin_emails),
    )
    missing = [
        name
        for name, value in ((ACCESS_TEAM_DOMAIN, domain), (ACCESS_AUD, aud), (ADMIN_EMAILS, emails))
        if not value
    ]
    if missing:
        return AdminPageDecision(None, f"{', '.join(missing)} not set")

    issuer = _team_issuer(domain)
    if issuer is None:
        return AdminPageDecision(
            None, f"{ACCESS_TEAM_DOMAIN} must be https://<team>.cloudflareaccess.com", True
        )
    if not _AUD_PATTERN.match(aud):
        return AdminPageDecision(None, f"{ACCESS_AUD} is not a valid AUD tag", True)
    entries = [item.strip() for item in emails.split(",") if item.strip()]
    if not entries or not all(_EMAIL_PATTERN.match(item) for item in entries):
        return AdminPageDecision(
            None, f"{ADMIN_EMAILS} must be comma-separated email addresses", True
        )
    parsed = AdminPageSettings(
        issuer=issuer,
        certs_url=f"{issuer}/cdn-cgi/access/certs",
        audience=aud,
        emails=frozenset(normalize_email(item) for item in entries),
    )
    count = len(parsed.emails)
    return AdminPageDecision(parsed, f"{count} allowed email{'' if count == 1 else 's'}")


# --- Public base URL (ADR-0015, AD2b) -------------------------------------------------------

PUBLIC_BASE_URL = "FRAMEFLOW_PUBLIC_BASE_URL"


def public_base_url(settings: Settings) -> str | None:
    """Return FRAMEFLOW_PUBLIC_BASE_URL as https://host[:port], or None if unset or malformed.

    Allowed: the https scheme, a host, an optional port and an optional trailing /. No other
    path, query, fragment or userinfo. See public_base_url_malformed for the startup warning.
    """

    raw = (settings.public_base_url or "").strip()
    if not raw:
        return None
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.hostname:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    if parts.path not in ("", "/") or "#" in raw or "?" in raw:
        return None
    host = parts.hostname
    if ":" in host:  # an IPv6 literal keeps its brackets
        host = f"[{host}]"
    return f"https://{host}" + (f":{port}" if port is not None else "")


def public_base_url_malformed(settings: Settings) -> bool:
    """True if FRAMEFLOW_PUBLIC_BASE_URL is set but cannot be used (then it counts as unset)."""

    return bool((settings.public_base_url or "").strip()) and public_base_url(settings) is None


def validate_settings(settings: Settings) -> None:
    """Raise ConfigurationError if settings reference invalid paths or unusable tokens."""

    library = Path(settings.photo_library)
    if not library.exists():
        raise ConfigurationError(f"Photo library path does not exist: {library}")
    if not library.is_dir():
        raise ConfigurationError(f"Photo library path is not a directory: {library}")

    db_parent = Path(settings.database_path).parent
    if db_parent.exists() and not db_parent.is_dir():
        raise ConfigurationError(f"Database path parent exists but is not a directory: {db_parent}")

    # ADR-0004: generated files must never be written inside the photo library.
    generated = Path(settings.generated_path).resolve()
    resolved_library = library.resolve()
    if generated == resolved_library or generated.is_relative_to(resolved_library):
        raise ConfigurationError(
            f"Generated files path must be outside the photo library: {settings.generated_path}"
        )
    if generated.exists() and not generated.is_dir():
        raise ConfigurationError(f"Generated files path is not a directory: {generated}")

    validate_auth_settings(settings)
    validate_link_key_setting(settings)
    validate_reference_sync_settings(settings)
    validate_reference_budget_settings(settings)
