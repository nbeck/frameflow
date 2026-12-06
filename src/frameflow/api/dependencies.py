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

from frameflow.config import Settings, admin_token, load_settings, parse_display_tokens
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.history import RotationHistoryRepository
from frameflow.infrastructure.logging import get_logger
from frameflow.rotation import RotationEngine
from frameflow.scanning import ScanScheduler, SyncState
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.storage import DEFAULT_LIBRARY_ID, PhotoRepository, initialize_database
from frameflow.workers.sync import get_shared_scheduler as _get_shared_scheduler
from frameflow.workers.sync import get_sync_state as _get_sync_state

_auth_logger = get_logger("frameflow.api.auth")

DISPLAY_ID_PATH_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"


@lru_cache
def get_settings() -> Settings:
    """Return the application settings."""

    return load_settings()


@lru_cache
def get_database_connection() -> sqlite3.Connection:
    """Return the shared SQLite database connection, initializing the schema on first run."""

    settings = load_settings()
    database_path = Path(settings.database_path)
    return initialize_database(database_path)


@lru_cache
def get_display_image_cache() -> DisplayImageCache:
    """Return the shared display JPEG cache."""

    settings = get_settings()
    return DisplayImageCache(
        root=Path(settings.generated_path),
        max_edge=settings.display_max_edge,
    )


@lru_cache
def get_display_failures() -> DisplayFailures:
    """Return the shared in-memory record of display JPEG failures."""

    return DisplayFailures()


def get_photo_service() -> PhotoService:
    """Return the photo service."""

    connection = get_database_connection()
    return PhotoService(
        photo_repository=PhotoRepository(connection),
        history_repository=RotationHistoryRepository(connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=get_display_image_cache(),
        display_failures=get_display_failures(),
    )


def get_sync_state() -> SyncState:
    """Return the shared in-memory sync state."""

    return _get_sync_state()


def get_scan_scheduler() -> ScanScheduler:
    """Return the shared ScanScheduler."""

    return _get_shared_scheduler(get_settings(), get_database_connection())


# --- Authentication (ADR-0011) ---------------------------------------------------------


@dataclass(frozen=True)
class AuthConfig:
    """Parsed authentication settings."""

    disabled: bool
    admin_token: str | None = None
    display_tokens: Mapping[str, str] = field(default_factory=dict)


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


def _tokens_match(presented: str | None, expected: str | None) -> bool:
    """Compare in constant time: fixed-length digests, and a dummy when nothing is expected."""

    presented_digest = hashlib.sha256((presented or "").encode()).digest()
    expected_digest = hashlib.sha256((expected or _DUMMY_TOKEN).encode()).digest()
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


def get_display_library_id(
    display_id: Annotated[str, FastAPIPath(pattern=DISPLAY_ID_PATH_PATTERN)],
) -> str:
    """Return the library a display rotates through (ADR-0014).

    Every display maps to the default library until RM4 binds displays to libraries in the
    displays table.
    """

    return DEFAULT_LIBRARY_ID


def require_display_token(
    request: Request,
    display_id: Annotated[str, FastAPIPath(pattern=DISPLAY_ID_PATH_PATTERN)],
    auth: Annotated[AuthConfig, Depends(get_auth_config)],
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    # No pattern: a 422 body would echo the rejected value back.
    token: Annotated[str | None, Query(include_in_schema=True)] = None,
) -> None:
    """Require the display's own token, as ?token= or an Authorization: Bearer header."""

    if auth.disabled:
        return
    presented = token if token is not None else (credentials.credentials if credentials else None)
    if not _tokens_match(presented, auth.display_tokens.get(display_id)):
        client_ip = request.client.host if request.client else "unknown"
        _auth_logger.warning(
            "auth_failed: scope=display display_id=%s client_ip=%s", display_id, client_ip
        )
        raise _unauthorized()
