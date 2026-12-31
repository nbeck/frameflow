"""API dependency providers."""

import hashlib
import hmac
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends, HTTPException, Query, Request
from fastapi import Path as FastAPIPath
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from frameflow.config import (
    AdminPageSettings,
    ConfigurationError,
    Settings,
    admin_page_settings,
    admin_token,
    link_key,
    load_settings,
    parse_display_tokens,
)
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.history import RotationHistoryRepository
from frameflow.infrastructure.logging import get_logger
from frameflow.rotation import RotationEngine
from frameflow.scanning import ScanScheduler, SyncState
from frameflow.security.access_jwt import (
    ACCESS_JWT_HEADER,
    AccessDeniedError,
    AccessKeySet,
    AdminIdentity,
    verify_access_jwt,
)
from frameflow.security.link_crypto import cipher_from_key
from frameflow.services import PhotoService
from frameflow.services.display_repeat import DisplayRepeatWindow
from frameflow.services.health_probe import RECENT_FAILURE_SECONDS, HealthProbe
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.services.prefetch import Prefetcher
from frameflow.services.reference_fetch import ReferenceFetcher, get_apple_pause
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayRepository,
    LibraryRepository,
    PhotoRepository,
    ServerConnection,
    initialize_database,
)
from frameflow.workers.reference_sync import ReferenceSyncState
from frameflow.workers.reference_sync import get_reference_sync_state as _get_reference_sync_state
from frameflow.workers.sync import get_shared_scheduler as _get_shared_scheduler
from frameflow.workers.sync import get_sync_state as _get_sync_state

_auth_logger = get_logger("frameflow.api.auth")

DISPLAY_ID_PATH_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"


@lru_cache
def get_settings() -> Settings:
    """Return the application settings."""

    return load_settings()


@lru_cache
def get_database_connection() -> ServerConnection:
    """Return the shared SQLite database connection, initializing the schema on first run."""

    settings = load_settings()
    database_path = Path(settings.database_path)
    return initialize_database(database_path)


@lru_cache
def get_health_probe() -> HealthProbe:
    """Return the shared, cached database write check (#197)."""

    def shared_connection_failure_seconds() -> float:
        # Startup opens the connection; a health check never does.
        if not get_database_connection.cache_info().currsize:
            return 0.0
        return get_database_connection().write_failure_seconds(RECENT_FAILURE_SECONDS)

    return HealthProbe(Path(get_settings().database_path), shared_connection_failure_seconds)


@lru_cache
def get_display_image_cache() -> DisplayImageCache:
    """Return the shared display JPEG cache."""

    settings = get_settings()
    return DisplayImageCache(
        root=Path(settings.generated_path),
        max_edge=settings.display_max_edge,
        reference_cap_bytes=settings.reference_cache_max_mb * 1024 * 1024,
    )


@lru_cache
def get_display_failures() -> DisplayFailures:
    """Return the shared in-memory record of display JPEG failures."""

    return DisplayFailures()


@lru_cache
def get_display_repeat_window() -> DisplayRepeatWindow:
    """Return the shared in-memory window of the last photo served to each display (#177)."""

    return DisplayRepeatWindow(get_settings().display_repeat_seconds)


@lru_cache
def get_request_budget() -> RequestBudget:
    """Return the shared Apple request budget (ADR-0014, RM7a), in memory."""

    settings = get_settings()
    return RequestBudget(settings.apple_budget_per_library_per_hour, settings.apple_budget_per_hour)


@lru_cache
def get_reference_fetcher() -> ReferenceFetcher | None:
    """Return the shared request-path rendition fetcher (ADR-0014, RM6a).

    None unless FRAMEFLOW_REFERENCE_SYNC_ENABLED is true, FRAMEFLOW_LINK_KEY is set and
    FRAMEFLOW_MAX_REFERENCE_LIBRARIES is above 0 (RM7b kill switch): then
    no display request calls Apple, and a reference photo with no cached JPEG is skipped.
    """

    settings = get_settings()
    key = link_key(settings)
    if settings.max_reference_libraries == 0 or not settings.reference_sync_enabled or key is None:
        return None
    return ReferenceFetcher(
        LibraryRepository(get_database_connection()),
        cipher_from_key(key),
        get_apple_pause(),
        budget=get_request_budget(),
    )


@lru_cache
def get_prefetcher() -> Prefetcher | None:
    """Return the shared prefetcher of each display's next reference photo (RM6b).

    None when there is no reference fetcher: then nothing is prefetched.
    """

    return Prefetcher() if get_reference_fetcher() is not None else None


def get_photo_service() -> PhotoService:
    """Return the photo service."""

    connection = get_database_connection()
    return PhotoService(
        photo_repository=PhotoRepository(connection),
        history_repository=RotationHistoryRepository(connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=get_display_image_cache(),
        display_failures=get_display_failures(),
        reference_fetcher=get_reference_fetcher(),
        prefetcher=get_prefetcher(),
        repeat_window=get_display_repeat_window(),
    )


def get_display_repository() -> DisplayRepository:
    """Return the repository of reference-library displays (ADR-0014)."""

    return DisplayRepository(get_database_connection())


def get_history_repository() -> RotationHistoryRepository:
    """Return the display history repository on the shared connection (admin page reads)."""

    return RotationHistoryRepository(get_database_connection())


def get_library_repository() -> LibraryRepository:
    """Return the library repository on the shared connection (read-only use in /status)."""

    return LibraryRepository(get_database_connection())


def get_reference_sync_state() -> ReferenceSyncState:
    """Return the reference sync worker's in-memory state (RM5c)."""

    return _get_reference_sync_state()


def get_sync_state() -> SyncState:
    """Return the shared in-memory sync state."""

    return _get_sync_state()


def get_scan_scheduler() -> ScanScheduler:
    """Return the shared ScanScheduler."""

    return _get_shared_scheduler(get_settings(), get_database_connection())


# --- Authentication (ADR-0011) ---------------------------------------------------------


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


@dataclass(frozen=True)
class AuthConfig:
    """Parsed authentication settings.

    display_digests holds the SHA-256 of each FRAMEFLOW_DISPLAY_TOKENS token, computed once
    here so a request hashes only the presented token.
    """

    disabled: bool
    admin_token: str | None = None
    display_tokens: Mapping[str, str] = field(default_factory=dict)
    display_digests: Mapping[str, bytes] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        digests = {display_id: _digest(token) for display_id, token in self.display_tokens.items()}
        object.__setattr__(self, "display_digests", digests)


@dataclass(frozen=True)
class DisplayPrincipal:
    """An authenticated display and the library it rotates through (ADR-0014)."""

    display_id: str
    library_id: str


@lru_cache
def get_auth_config() -> AuthConfig:
    """Return the authentication settings, parsed once (validated at startup)."""

    settings = get_settings()
    return AuthConfig(
        disabled=settings.auth_disabled,
        admin_token=admin_token(settings),
        display_tokens=parse_display_tokens(settings),
    )


_bearer = HTTPBearer(auto_error=False, description="FrameFlow token (ADR-0011).")

# Compared against when a display_id has no token, so every failure takes the same path.
_DUMMY_TOKEN = "frameflow-no-such-display-token-000000000000"  # noqa: S105 (not a secret)
_DUMMY_DIGEST = _digest(_DUMMY_TOKEN)


def _tokens_match(presented: str | None, expected: str | None) -> bool:
    """Compare in constant time: fixed-length digests, and a dummy when nothing is expected."""

    presented_digest = _digest(presented or "")
    expected_digest = _digest(expected or _DUMMY_TOKEN)
    return (
        hmac.compare_digest(presented_digest, expected_digest)
        and presented is not None
        and expected is not None
    )


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail="Missing or invalid token.",
        headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
    )


def _lookup_unavailable() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Service temporarily unavailable.",
        headers={"Retry-After": "5", "Cache-Control": "no-store"},
    )


def require_admin_token(
    request: Request,
    auth: Annotated[AuthConfig, Depends(get_auth_config)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> None:
    """Require the admin token as an Authorization: Bearer header (never a query parameter)."""

    if auth.disabled:
        return
    presented = credentials.credentials if credentials else None
    if not _tokens_match(presented, auth.admin_token):
        _auth_logger.warning("auth_failed: scope=admin path=%s", request.url.path)
        raise _unauthorized()


def require_display_token(
    request: Request,
    display_id: Annotated[str, FastAPIPath(pattern=DISPLAY_ID_PATH_PATTERN)],
    auth: Annotated[AuthConfig, Depends(get_auth_config)],
    displays: Annotated[DisplayRepository, Depends(get_display_repository)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    # No pattern: a 422 body would echo the rejected value back.
    token: Annotated[str | None, Query(include_in_schema=True)] = None,
) -> DisplayPrincipal:
    """Require the display's own token, as ?token= or an Authorization: Bearer header.

    Every request does the same work whatever the display_id: one displays-table lookup,
    one hash of the presented token and one constant-time compare (ADR-0014). A display in
    FRAMEFLOW_DISPLAY_TOKENS wins over the table and always rotates the default library; the
    library comes only from the source whose digest was compared.
    """

    try:
        row = displays.get(display_id)
    except sqlite3.OperationalError:
        # Busy past the busy timeout: never a 401 (it would tell a screen its token is bad).
        _auth_logger.warning("auth_lookup_unavailable: display_id=%s", display_id)
        raise _lookup_unavailable() from None

    env_digest = auth.display_digests.get(display_id)
    expected: bytes
    library_id: str | None
    if env_digest is not None:
        expected, library_id = env_digest, DEFAULT_LIBRARY_ID
    elif row is not None:
        expected, library_id = bytes.fromhex(row.token_sha256), row.library_id
    else:
        expected, library_id = _DUMMY_DIGEST, None

    if auth.disabled:
        return DisplayPrincipal(display_id, library_id or DEFAULT_LIBRARY_ID)

    presented = token if token is not None else (credentials.credentials if credentials else None)
    matched = hmac.compare_digest(_digest(presented or ""), expected)
    if not (matched and presented is not None and library_id is not None):
        client_ip = request.client.host if request.client else "unknown"
        _auth_logger.warning(
            "auth_failed: scope=display display_id=%s client_ip=%s", display_id, client_ip
        )
        raise _unauthorized()
    return DisplayPrincipal(display_id, library_id)


def get_display_library_id(
    principal: Annotated[DisplayPrincipal, Depends(require_display_token)],
) -> str:
    """Return the library the authenticated display rotates through (ADR-0014)."""

    return principal.library_id


def check_display_sources(settings: Settings, connection: sqlite3.Connection) -> tuple[int, int]:
    """Fail startup if a display_id is in both FRAMEFLOW_DISPLAY_TOKENS and the displays table.

    Returns (env count, table count). The error names display IDs only, never a token.
    """

    env_ids = set(parse_display_tokens(settings))
    table_ids = DisplayRepository(connection).list_ids()
    both = sorted(env_ids & table_ids)
    if both:
        names = ", ".join(f"'{display_id}'" for display_id in both)
        raise ConfigurationError(
            f"display_id {names} is in both FRAMEFLOW_DISPLAY_TOKENS and the displays table; "
            "remove one"
        )
    return len(env_ids), len(table_ids)


# --- Admin page (ADR-0015) -------------------------------------------------------------

_admin_logger = get_logger("frameflow.api.admin")


@lru_cache
def get_admin_page_settings() -> AdminPageSettings | None:
    """Return the parsed Access settings, or None when /admin is off (missing or malformed)."""

    return admin_page_settings(get_settings()).settings


@lru_cache
def get_access_key_set() -> AccessKeySet | None:
    """Return the shared Access key cache, or None when /admin is off."""

    settings = get_admin_page_settings()
    return AccessKeySet(settings.certs_url) if settings is not None else None


def require_admin_identity(
    request: Request,
    settings: Annotated[AdminPageSettings | None, Depends(get_admin_page_settings)],
    keys: Annotated[AccessKeySet | None, Depends(get_access_key_set)],
) -> AdminIdentity:
    """Require a valid Cloudflare Access JWT on /admin (ADR-0015).

    Off (a setting missing or malformed): 404, the app's normal not-found. On: every failure
    raises AccessDeniedError, which the admin handler turns into one identical 403. The admin
    bearer token and display tokens are never read, and FRAMEFLOW_AUTH_DISABLED has no
    effect here. A plain def: FastAPI runs it in the threadpool, so a key fetch never
    blocks the event loop.
    """

    if settings is None or keys is None:
        raise HTTPException(status_code=404)
    try:
        return verify_access_jwt(request.headers.get(ACCESS_JWT_HEADER), settings, keys)
    except AccessDeniedError as denied:
        _admin_logger.info(
            "admin_access_denied: reason=%s path=%s", denied.reason, request.url.path
        )
        raise
