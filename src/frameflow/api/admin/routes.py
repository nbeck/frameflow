# SPDX-License-Identifier: Apache-2.0
"""The /admin router (ADR-0015): Access-protected pages, display actions and static files.

The display actions (AD2b) and the library actions (AD3) are the only writes. Every POST
needs the CSRF field; every write takes the shared write lock; each action logs one
`admin_action` audit line with the operator's email, IDs and outcome, never a token,
digest, ciphertext, link or JWT.
"""

import re
import sqlite3
import time
import traceback
from contextlib import closing
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.exceptions import HTTPException as StarletteHTTPException

from frameflow import __version__
from frameflow.api.admin.pages import (
    NOT_SEEN_AFTER,
    SOURCE_TABLE,
    display_counts,
    display_views,
    library_detail,
    library_views,
    overview,
    same_time_yesterday,
    settings_groups,
    stopped_displays,
)
from frameflow.api.admin.security import AdminHeadersMiddleware, csrf_token, verify_csrf
from frameflow.api.admin.timefmt import format_duration, format_time
from frameflow.api.dependencies import (
    AuthConfig,
    get_admin_page_settings,
    get_auth_config,
    get_database_connection,
    get_display_failures,
    get_display_image_cache,
    get_display_repository,
    get_health_probe,
    get_history_repository,
    get_library_repository,
    get_reference_sync_state,
    get_request_budget,
    get_settings,
    require_admin_identity,
)
from frameflow.config import Settings, admin_token, link_key, public_base_url
from frameflow.config.loader import DISPLAY_ID_PATTERN
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import Library, is_valid_library_id
from frameflow.history import RotationHistoryRepository
from frameflow.infrastructure.logging import get_logger
from frameflow.security.access_jwt import AccessDeniedError, AdminIdentity
from frameflow.security.link_crypto import LinkCipher, cipher_from_key
from frameflow.security.stored_links import stored_key_version
from frameflow.services.displays import (
    DisplayError,
    NoSuchDisplayError,
    StoredUrlUnreadableError,
    TokenGenerationError,
    add_display,
    display_url,
    make_new_url,
    remove_display,
    stored_token,
)
from frameflow.services.health_probe import HealthProbe
from frameflow.services.libraries import (
    DISPLAY_ID_RULE,
    NAME_RULE,
    LibraryError,
    NoSuchLibraryError,
    NotHeldError,
    ProviderMismatchError,
    accept_held_sync,
    add_album,
    check_album_form,
    parse_link,
    remove_library,
    replace_link,
)
from frameflow.services.photo_service import write_lock
from frameflow.services.reference_fetch import ApplePause, get_apple_pause
from frameflow.services.request_budget import RequestBudget
from frameflow.services.status import library_summaries
from frameflow.storage import (
    DEFAULT_LIBRARY_ID,
    DisplayRepository,
    LibraryRepository,
    open_read_only,
)
from frameflow.storage.displays import DisplayRow
from frameflow.storage.schema import SCHEMA_VERSION
from frameflow.workers.reference_sync import ReferenceSyncState

_audit_logger = get_logger("frameflow.api.admin")

STATIC_DIR = Path(__file__).parent / "static"
STATIC_CACHE_CONTROL = "private, max-age=604800"
# The only files /admin/static serves; anything else is 404.
STATIC_FILES = {
    "admin.css": "text/css; charset=utf-8",
    "admin.js": "text/javascript; charset=utf-8",
    "fonts/figtree-semibold.woff2": "font/woff2",
    "fonts/charis-regular.woff2": "font/woff2",
    "fonts/nunito-wght.ttf": "font/ttf",
}
# Section ids for the sidebar; only pages that exist are listed.
NAV = (
    ("overview", "Overview", "/admin"),
    ("libraries", "Libraries", "/admin/libraries"),
    ("displays", "Displays", "/admin/displays"),
    ("settings", "Settings", "/admin/settings"),
)

_environment = Environment(
    loader=PackageLoader("frameflow.api.admin", "templates"),
    autoescape=True,
    undefined=StrictUndefined,
)
templates = Jinja2Templates(env=_environment)

# One fixed body for every denial, whatever the reason (ADR-0015). Unstyled: the stylesheet
# sits behind the same check.
FORBIDDEN_BODY = (
    resources.files("frameflow.api.admin")
    .joinpath("templates/forbidden.html")
    .read_text(encoding="utf-8")
    .encode()
)

router = APIRouter(
    prefix="/admin",
    include_in_schema=False,
    dependencies=[Depends(require_admin_identity)],
)

Identity = Annotated[AdminIdentity, Depends(require_admin_identity)]


def _footer(request: Request) -> dict[str, str | int | None]:
    started = getattr(request.app.state, "started_monotonic", None)
    uptime = format_duration(time.monotonic() - started) if started is not None else None
    return {
        "version": __version__,
        "schema_version": SCHEMA_VERSION,
        "uptime": uptime,
        "now": format_time(datetime.now(UTC)),
    }


def _render(
    request: Request,
    identity: AdminIdentity,
    name: str,
    section: str,
    status_code: int = 200,
    **context: object,
) -> Response:
    return templates.TemplateResponse(
        request,
        name,
        {
            "identity_email": identity.email,
            "nav": NAV,
            "section": section,
            "static_version": __version__,
            "footer": _footer(request),
            "csrf": csrf_token(identity.sub),
            **context,
        },
        status_code=status_code,
    )


class PageData:
    """What the Overview, Libraries and Displays pages read, built once per request."""

    def __init__(
        self,
        libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
        displays: Annotated[DisplayRepository, Depends(get_display_repository)],
        history: Annotated[RotationHistoryRepository, Depends(get_history_repository)],
        auth: Annotated[AuthConfig, Depends(get_auth_config)],
        reference_sync: Annotated[ReferenceSyncState, Depends(get_reference_sync_state)],
        budget: Annotated[RequestBudget, Depends(get_request_budget)],
        pause: Annotated[ApplePause, Depends(get_apple_pause)],
        cache: Annotated[DisplayImageCache, Depends(get_display_image_cache)],
    ) -> None:
        self.now = datetime.now(UTC)
        self.pause = pause
        self.cache = cache
        self.reference_sync = reference_sync
        self.library_rows = libraries.list()
        self.display_rows = displays.list()
        self.last_seen = history.last_seen_by_client()
        # Environment display ids only: the tokens stay in AuthConfig.
        self.displays = display_views(
            self.display_rows,
            sorted(auth.display_tokens),
            self.library_rows,
            self.last_seen,
            self.now,
        )
        self.libraries = library_views(
            self.library_rows,
            library_summaries(libraries, reference_sync, budget, pause, cache),
            display_counts(self.displays),
            self.now,
        )
        self._history = history

    def served_since(self, display_id: str, since: datetime) -> int:
        return self._history.count_since(display_id, since)

    def stopped_displays(self) -> tuple[str, ...]:
        """Table displays only: an environment display never gets this warning (#197)."""

        return stopped_displays(
            (row.display_id for row in self.display_rows),
            self.last_seen,
            self._history.served_between(*same_time_yesterday(self.now)),
            self.now,
        )


Data = Annotated[PageData, Depends()]


def read_overview(
    settings: Annotated[Settings, Depends(get_settings)],
    auth: Annotated[AuthConfig, Depends(get_auth_config)],
    reference_sync: Annotated[ReferenceSyncState, Depends(get_reference_sync_state)],
    budget: Annotated[RequestBudget, Depends(get_request_budget)],
    pause: Annotated[ApplePause, Depends(get_apple_pause)],
    cache: Annotated[DisplayImageCache, Depends(get_display_image_cache)],
) -> tuple[PageData, tuple[str, ...]] | None:
    """The Overview's data and its stopped displays, or None if the database can't be read.

    Read on its own read-only connection, never the shared one: the page that reports a stuck
    database must load while it is stuck, and must not show a stuck connection's old data.
    """

    try:
        with closing(open_read_only(Path(settings.database_path))) as connection:
            data = PageData(
                LibraryRepository(connection),
                DisplayRepository(connection),
                RotationHistoryRepository(connection),
                auth,
                reference_sync,
                budget,
                pause,
                cache,
            )
            return data, data.stopped_displays()
    except sqlite3.Error as exc:
        _audit_logger.warning(
            "admin overview: the database could not be read (%s)",
            getattr(exc, "sqlite_errorname", type(exc).__name__),
        )
        return None


@router.get("")
def admin_overview(
    request: Request,
    identity: Identity,
    read: Annotated[tuple[PageData, tuple[str, ...]] | None, Depends(read_overview)],
    probe: Annotated[HealthProbe, Depends(get_health_probe)],
    pause: Annotated[ApplePause, Depends(get_apple_pause)],
    failures: Annotated[DisplayFailures, Depends(get_display_failures)],
) -> Response:
    data, stopped = read if read is not None else (None, ())
    page = overview(
        data.libraries if data else (),
        data.displays if data else (),
        pause.ends_at(),
        len(failures.snapshot()),
        data.now if data else datetime.now(UTC),
        can_save=probe.writable(),
        readable=data is not None,
        stopped=stopped,
    )
    return _render(request, identity, "overview.html", "overview", page=page)


@router.get("/libraries")
def admin_libraries(
    request: Request,
    identity: Identity,
    data: Data,
    settings: Annotated[Settings, Depends(get_settings)],
    removed: str | None = None,
    cache_left: str | None = None,
) -> Response:
    used, limit = _cap(settings, data.library_rows)
    # The notice names only an ID that could be a library; anything else is dropped.
    notice = removed if removed is not None and is_valid_library_id(removed) else None
    return _render(
        request,
        identity,
        "libraries.html",
        "libraries",
        libraries=data.libraries,
        used=used,
        limit=limit,
        removed=notice,
        cache_left=notice is not None and cache_left == "1",
    )


@router.get("/libraries/{library_id}")
def admin_library(
    request: Request,
    identity: Identity,
    data: Data,
    settings: Annotated[Settings, Depends(get_settings)],
    library_id: str,
    done: str | None = None,
) -> Response:
    library = next((row for row in data.library_rows if row.id == library_id), None)
    view = next((row for row in data.libraries if row.id == library_id), None)
    if library is None or view is None:
        raise StarletteHTTPException(status_code=404)
    detail = library_detail(
        library,
        view,
        data.reference_sync.snapshot().get(library_id),
        None if library.provider == "local" else data.cache.library_usage(library_id),
        settings.reference_cache_max_mb,
        data.displays,
    )
    notice = DONE_NOTICES.get(done or "")
    return _render(
        request,
        identity,
        "library.html",
        "libraries",
        detail=detail,
        notice=notice,
        sync_note=_sync_note(request, settings) if notice is not None else None,
        held=library.status_detail == "anomaly",
    )


@router.get("/displays")
def admin_displays(
    request: Request, identity: Identity, data: Data, removed: str | None = None
) -> Response:
    # The notice names only an ID that could be a display; anything else is dropped.
    notice = removed if removed is not None and _valid_display_id(removed) else None
    return _render(
        request, identity, "displays.html", "displays", displays=data.displays, removed=notice
    )


# --- Display actions (AD2b, ADR-0015) ---------------------------------------------------
#
# Declared before /displays/{display_id} so /displays/new is never read as a display ID.

# A Host header good enough to build a URL from; anything else gets the placeholder.
_HOST = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")
PLACEHOLDER_BASE = "https://<your-host>"
NO_KEY = "FRAMEFLOW_LINK_KEY is not set, so display URLs cannot be stored or shown."
NOT_STORED = "URL not stored. Make a new URL to store it."
UNREADABLE = "The stored URL could not be read. Make a new URL to replace it."
DB_BUSY = "The database is busy. Nothing was changed; try again."
ID_RULE = "Display ID: 1-64 letters, numbers, - and _ (for example grandma-kitchen)."
CHOOSE_LIBRARY = "Choose an iCloud album library."
MISMATCH = "The ID did not match; nothing was removed."
Connection = Annotated[sqlite3.Connection, Depends(get_database_connection)]
Config = Annotated[Settings, Depends(get_settings)]
Auth = Annotated[AuthConfig, Depends(get_auth_config)]


class FormExpiredError(Exception):
    """A POST without this process's CSRF token for the signed-in subject."""

    def __init__(self, identity: AdminIdentity, back: str) -> None:
        super().__init__("form expired")
        self.identity = identity
        self.back = back


def _valid_display_id(value: str) -> bool:
    return DISPLAY_ID_PATTERN.fullmatch(value) is not None


async def require_csrf(request: Request, identity: Identity) -> dict[str, str]:
    """Read the form and check its csrf field; return the other text fields.

    Failure raises FormExpiredError (403 page). The field value is never logged.
    """

    form = await request.form()
    token = form.get("csrf")
    if not isinstance(token, str) or not verify_csrf(identity.sub, token):
        display_id = request.path_params.get("display_id")
        library_id = request.path_params.get("library_id")
        if isinstance(library_id, str) and is_valid_library_id(library_id):
            back = f"/admin/libraries/{library_id}"
        elif request.url.path.startswith(("/admin/albums/", "/admin/libraries/")):
            back = "/admin/libraries"
        elif isinstance(display_id, str) and _valid_display_id(display_id):
            back = f"/admin/displays/{display_id}"
        else:
            back = "/admin/displays"
        raise FormExpiredError(identity, back)
    return {name: value for name, value in form.items() if isinstance(value, str)}


Form = Annotated[dict[str, str], Depends(require_csrf)]


def _audit(
    identity: AdminIdentity, action: str, library_id: str, display_id: str, outcome: str
) -> None:
    """One INFO line per action. IDs reach here validated, so they cannot break the line."""

    _audit_logger.info(
        "admin_action: email=%s action=%s library_id=%s display_id=%s outcome=%s",
        identity.email,
        action,
        library_id,
        display_id,
        outcome,
    )


def _base_url(request: Request, settings: Settings) -> tuple[str, bool]:
    """The start of a shown URL, and whether it came from FRAMEFLOW_PUBLIC_BASE_URL."""

    configured = public_base_url(settings)
    if configured is not None:
        return configured, True
    host = request.headers.get("host", "")
    return (f"https://{host}" if _HOST.fullmatch(host) else PLACEHOLDER_BASE), False


def _table_display(
    connection: sqlite3.Connection, auth: AuthConfig, display_id: str
) -> DisplayRow | None:
    """The table display for an action route, or None (env, unknown or malformed: 404)."""

    if not _valid_display_id(display_id) or display_id in auth.display_tokens:
        return None
    return DisplayRepository(connection).get(display_id)


def _not_found(identity: AdminIdentity, action: str, display_id: str) -> StarletteHTTPException:
    _audit(identity, action, "-", display_id if _valid_display_id(display_id) else "-", "not_found")
    return StarletteHTTPException(status_code=404)


def _write_cipher(settings: Settings, connection: sqlite3.Connection) -> LinkCipher | None:
    """A cipher that writes at the stored key version, or None when there is no key."""

    key = link_key(settings)
    return None if key is None else cipher_from_key(key, stored_key_version(connection))


def _message(
    request: Request,
    identity: AdminIdentity,
    status_code: int,
    title: str,
    text: str,
    display_id: str,
) -> Response:
    return _render(
        request,
        identity,
        "display_message.html",
        "displays",
        status_code=status_code,
        heading=title,
        text=text,
        display_id=display_id,
    )


def _url_page(
    request: Request,
    identity: AdminIdentity,
    settings: Settings,
    display_id: str,
    token: str,
    notice: str | None,
    sync_note: str | None = None,
) -> Response:
    base, configured = _base_url(request, settings)
    return _render(
        request,
        identity,
        "display_url.html",
        "displays",
        display_id=display_id,
        url=display_url(base, display_id, token),
        base_configured=configured,
        notice=notice,
        sync_note=sync_note,
    )


def _reference_libraries(libraries: LibraryRepository) -> list[tuple[str, str]]:
    return [(row.id, row.name) for row in libraries.list() if row.id != DEFAULT_LIBRARY_ID]


def _add_form(
    request: Request,
    identity: AdminIdentity,
    libraries: LibraryRepository,
    status_code: int = 200,
    error: str | None = None,
    display_id: str = "",
    library_id: str = "",
) -> Response:
    return _render(
        request,
        identity,
        "display_new.html",
        "displays",
        status_code=status_code,
        libraries=_reference_libraries(libraries),
        error=error,
        entered_id=display_id,
        entered_library=library_id,
    )


@router.get("/displays/new")
def admin_display_new(
    request: Request,
    identity: Identity,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
) -> Response:
    return _add_form(request, identity, libraries)


@router.post("/displays/new")
def admin_display_add(
    request: Request,
    identity: Identity,
    form: Form,
    connection: Connection,
    settings: Config,
    auth: Auth,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
) -> Response:
    display_id = form.get("display_id", "").strip()
    library_id = form.get("library_id", "")
    choices = {library for library, _name in _reference_libraries(libraries)}
    shown_id = display_id if _valid_display_id(display_id) else "-"
    shown_library = library_id if library_id in choices else "-"

    def refuse(status_code: int, error: str, outcome: str = "refused") -> Response:
        _audit(identity, "add_display", shown_library, shown_id, outcome)
        # The entered ID goes back into the field (escaped), so a typo can be fixed.
        return _add_form(
            request, identity, libraries, status_code, error, display_id[:64], library_id
        )

    if not _valid_display_id(display_id):
        return refuse(400, ID_RULE)
    if library_id not in choices:
        return refuse(400, CHOOSE_LIBRARY)
    cipher = _write_cipher(settings, connection)
    if cipher is None:
        return refuse(503, NO_KEY)
    try:
        with write_lock:
            token = add_display(
                connection,
                cipher,
                display_id,
                library_id,
                env_tokens=dict(auth.display_tokens),
                admin_token=admin_token(settings),
            )
    except DisplayError as exc:
        return refuse(400, f"{str(exc)[:1].upper()}{str(exc)[1:]}.")
    except sqlite3.Error:
        return refuse(503, DB_BUSY, "error")
    _audit(identity, "add_display", library_id, display_id, "ok")
    return _url_page(
        request,
        identity,
        settings,
        display_id,
        token,
        f"Display {display_id} added. Paste this URL into DAKboard.",
    )


@router.post("/displays/{display_id}/url")
def admin_display_show_url(
    request: Request,
    identity: Identity,
    _form: Form,
    connection: Connection,
    settings: Config,
    auth: Auth,
    display_id: str,
) -> Response:
    display = _table_display(connection, auth, display_id)
    if display is None:
        raise _not_found(identity, "show_url", display_id)
    library_id = display.library_id
    key = link_key(settings)
    if key is None:
        _audit(identity, "show_url", library_id, display_id, "refused")
        return _message(request, identity, 503, f"Display URL for {display_id}", NO_KEY, display_id)
    try:
        token = stored_token(connection, cipher_from_key(key), display_id)
    except NoSuchDisplayError:
        raise _not_found(identity, "show_url", display_id) from None
    except StoredUrlUnreadableError:
        _audit(identity, "show_url", library_id, display_id, "error")
        return _message(
            request, identity, 409, f"Display URL for {display_id}", UNREADABLE, display_id
        )
    if token is None:
        _audit(identity, "show_url", library_id, display_id, "refused")
        return _message(
            request, identity, 409, f"Display URL for {display_id}", NOT_STORED, display_id
        )
    _audit(identity, "show_url", library_id, display_id, "ok")
    return _url_page(request, identity, settings, display_id, token, None)


@router.get("/displays/{display_id}/new-url")
def admin_display_new_url_confirm(
    request: Request, identity: Identity, connection: Connection, auth: Auth, display_id: str
) -> Response:
    display = _table_display(connection, auth, display_id)
    if display is None:
        raise StarletteHTTPException(status_code=404)
    return _render(
        request,
        identity,
        "display_new_url.html",
        "displays",
        display_id=display_id,
        url_stored=display.url_stored,
    )


@router.post("/displays/{display_id}/new-url")
def admin_display_new_url(
    request: Request,
    identity: Identity,
    _form: Form,
    connection: Connection,
    settings: Config,
    auth: Auth,
    display_id: str,
) -> Response:
    display = _table_display(connection, auth, display_id)
    if display is None:
        raise _not_found(identity, "new_url", display_id)
    library_id = display.library_id
    cipher = _write_cipher(settings, connection)
    if cipher is None:
        _audit(identity, "new_url", library_id, display_id, "refused")
        return _message(request, identity, 503, f"New URL for {display_id}", NO_KEY, display_id)
    try:
        with write_lock:
            token = make_new_url(
                connection,
                cipher,
                display_id,
                env_tokens=dict(auth.display_tokens),
                admin_token=admin_token(settings),
            )
    except NoSuchDisplayError:
        raise _not_found(identity, "new_url", display_id) from None
    except (DisplayError, sqlite3.Error):
        _audit(identity, "new_url", library_id, display_id, "error")
        return _message(request, identity, 503, f"New URL for {display_id}", DB_BUSY, display_id)
    _audit(identity, "new_url", library_id, display_id, "ok")
    return _url_page(
        request,
        identity,
        settings,
        display_id,
        token,
        "The old URL has stopped working. Paste this one into DAKboard.",
    )


def _remove_page(
    request: Request,
    identity: AdminIdentity,
    display_id: str,
    status_code: int = 200,
    error: str | None = None,
) -> Response:
    return _render(
        request,
        identity,
        "display_remove.html",
        "displays",
        status_code=status_code,
        display_id=display_id,
        error=error,
    )


@router.get("/displays/{display_id}/remove")
def admin_display_remove_confirm(
    request: Request, identity: Identity, connection: Connection, auth: Auth, display_id: str
) -> Response:
    if _table_display(connection, auth, display_id) is None:
        raise StarletteHTTPException(status_code=404)
    return _remove_page(request, identity, display_id)


@router.post("/displays/{display_id}/remove")
def admin_display_remove(
    request: Request,
    identity: Identity,
    form: Form,
    connection: Connection,
    auth: Auth,
    display_id: str,
) -> Response:
    display = _table_display(connection, auth, display_id)
    if display is None:
        raise _not_found(identity, "remove_display", display_id)
    library_id = display.library_id
    if form.get("confirm", "").strip() != display_id:
        _audit(identity, "remove_display", library_id, display_id, "refused")
        return _remove_page(request, identity, display_id, 400, MISMATCH)
    try:
        with write_lock:
            remove_display(connection, display_id)
    except NoSuchDisplayError:
        raise _not_found(identity, "remove_display", display_id) from None
    except sqlite3.Error:
        _audit(identity, "remove_display", library_id, display_id, "error")
        return _remove_page(request, identity, display_id, 503, DB_BUSY)
    _audit(identity, "remove_display", library_id, display_id, "ok")
    return RedirectResponse(f"/admin/displays?removed={display_id}", status_code=303)


@router.get("/displays/{display_id}")
def admin_display(request: Request, identity: Identity, data: Data, display_id: str) -> Response:
    view = next((row for row in data.displays if row.id == display_id), None)
    if view is None:
        raise StarletteHTTPException(status_code=404)
    served = data.served_since(display_id, data.now - NOT_SEEN_AFTER)
    return _render(
        request,
        identity,
        "display.html",
        "displays",
        display=view,
        served_last_24h=served,
        table_source=view.source == SOURCE_TABLE,
    )


# --- Add album (AD3a, ADR-0015) ----------------------------------------------------------
#
# The link is read only from the POST body, is never put back into a form, and never reaches
# a log line, a response or an exception message: errors are fixed texts or name IDs only.

UNEXPECTED = "Something went wrong. Nothing was changed; see the log and try again."
RESTART_TO_SYNC = "Restart FrameFlow to start syncing."
SYNC_DISABLED = "Set FRAMEFLOW_REFERENCE_SYNC_ENABLED=true and restart FrameFlow to start syncing."
# The page's words for the shared field rules (the CLI words them for its arguments).
FIELD_RULES = {
    NAME_RULE: f"Name {NAME_RULE}.",
    DISPLAY_ID_RULE: ID_RULE,
}


def _sentence(message: str) -> str:
    """A service message as page text: capital first letter and a closing period."""

    text = f"{message[:1].upper()}{message[1:]}"
    return text if text.endswith(".") else f"{text}."


def _log_unexpected(action: str, exc: BaseException) -> None:
    """Log an unexpected failure on a link route: the exception type and the file and line of
    each frame. Never the message, the source line or the locals, which could hold the link."""

    frames = ", ".join(
        f"{Path(frame.filename).name}:{frame.lineno}"
        for frame in traceback.extract_tb(exc.__traceback__)
    )
    _audit_logger.error(
        "admin_action_failed: action=%s error=%s frames=%s", action, type(exc).__name__, frames
    )


def _cap(settings: Settings, library_rows: list[Library]) -> tuple[int, int]:
    """(reference libraries stored, FRAMEFLOW_MAX_REFERENCE_LIBRARIES)."""

    used = sum(1 for row in library_rows if row.provider != "local")
    return used, settings.max_reference_libraries


def _album_form(
    request: Request,
    identity: AdminIdentity,
    settings: Settings,
    libraries: LibraryRepository,
    status_code: int = 200,
    error: str | None = None,
    entered: tuple[str, str, str] = ("", "", ""),
) -> Response:
    used, limit = _cap(settings, libraries.list())
    library_id, name, display_id = entered
    return _render(
        request,
        identity,
        "album_new.html",
        "libraries",
        status_code=status_code,
        error=error,
        used=used,
        limit=limit,
        entered_library=library_id,
        entered_name=name,
        entered_display=display_id,
    )


def _sync_note(request: Request, settings: Settings) -> str | None:
    """None when the reference sync worker runs; otherwise what starts syncing (Q3)."""

    if getattr(request.app.state, "reference_worker_running", False):
        return None
    return RESTART_TO_SYNC if settings.reference_sync_enabled else SYNC_DISABLED


@router.get("/albums/new")
def admin_album_new(
    request: Request,
    identity: Identity,
    settings: Config,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
) -> Response:
    return _album_form(request, identity, settings, libraries)


@router.post("/albums/new")
def admin_album_add(
    request: Request,
    identity: Identity,
    form: Form,
    connection: Connection,
    settings: Config,
    auth: Auth,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
) -> Response:
    library_id = form.get("library_id", "").strip()
    name = form.get("name", "")
    display_id = form.get("display_id", "").strip()
    # Read once; never passed to a template, a log call or an exception.
    link_text = form.pop("link", "")
    shown_library = library_id if is_valid_library_id(library_id) else "-"
    shown_display = display_id if _valid_display_id(display_id) else "-"
    # Entered values go back into the fields (escaped), cut to their field length. Never the link.
    entered = (library_id[:32], name[:100], display_id[:64])

    def refuse(status_code: int, error: str, outcome: str = "refused") -> Response:
        _audit(identity, "add_album", shown_library, shown_display, outcome)
        return _album_form(request, identity, settings, libraries, status_code, error, entered)

    try:
        try:
            check_album_form(library_id, name, display_id)
        except LibraryError as exc:
            return refuse(400, FIELD_RULES.get(str(exc)) or _sentence(str(exc)))
        cipher = _write_cipher(settings, connection)
        if cipher is None:
            return refuse(503, NO_KEY)
        try:
            with write_lock:
                added = add_album(
                    connection,
                    cipher,
                    library_id=library_id,
                    name=name,
                    link_text=link_text,
                    display_id=display_id,
                    limit=settings.max_reference_libraries,
                    env_tokens=dict(auth.display_tokens),
                    admin_token=admin_token(settings),
                )
        except TokenGenerationError as exc:
            return refuse(503, _sentence(str(exc)), "error")
        except (LibraryError, DisplayError) as exc:
            return refuse(400, _sentence(str(exc)))
        except sqlite3.Error:
            return refuse(503, DB_BUSY, "error")
    except Exception as exc:  # last-resort guard: no traceback that could hold the link
        _log_unexpected("add_album", exc)
        return refuse(500, UNEXPECTED, "error")
    _audit(identity, "add_album", library_id, display_id, "ok")
    return _url_page(
        request,
        identity,
        settings,
        display_id,
        added.token,
        f"Library {library_id} added. Paste this URL into DAKboard. "
        "Photos appear after the first sync.",
        _sync_note(request, settings),
    )


# --- Library actions: replace link, accept held sync, remove (AD3b, ADR-0015) -------------
#
# Same rules as Add album: the link is read only from the POST body and never shown, logged
# or put in an exception. The default library and local libraries have no actions (404).

LINK_FORMS = {"ck": "a current album link", "ss": "a legacy album link"}
LIBRARY_FORMS = {"ck": "current album links", "ss": "legacy album links"}
DONE_NOTICES = {
    "relinked": "Link replaced. The next sync uses it.",
    "accepted": "Held sync accepted. It applies at the next scheduled poll.",
}
NOT_HELD = "No held sync; nothing to accept."
CACHE_LEFT = "The library was removed, but some cached images could not be deleted. See the log."


def _action_library(libraries: LibraryRepository, library_id: str) -> Library | None:
    """The reference library for an action route, or None (default, local, unknown: 404)."""

    if not is_valid_library_id(library_id) or library_id == DEFAULT_LIBRARY_ID:
        return None
    library = libraries.get(library_id)
    return None if library is None or library.provider == "local" else library


def _library_not_found(
    identity: AdminIdentity, action: str, library_id: str
) -> StarletteHTTPException:
    shown = library_id if is_valid_library_id(library_id) else "-"
    _audit(identity, action, shown, "-", "not_found")
    return StarletteHTTPException(status_code=404)


def _library_message(
    request: Request,
    identity: AdminIdentity,
    status_code: int,
    library: Library,
    title: str,
    text: str,
) -> Response:
    return _render(
        request,
        identity,
        "library_message.html",
        "libraries",
        status_code=status_code,
        heading=title,
        text=text,
        library=library,
    )


def _mismatch_text(exc: ProviderMismatchError) -> str:
    """Names the two link forms, never the link (Q5: a change of form is refused)."""

    return (
        f"That is {LINK_FORMS.get(exc.link_provider, 'another kind of link')}; this library "
        f"uses {LIBRARY_FORMS.get(exc.library_provider, 'another kind')}. To change form, "
        "add a new library."
    )


def _link_form(
    request: Request,
    identity: AdminIdentity,
    library: Library,
    status_code: int = 200,
    error: str | None = None,
) -> Response:
    return _render(
        request,
        identity,
        "library_link.html",
        "libraries",
        status_code=status_code,
        library=library,
        error=error,
    )


@router.get("/libraries/{library_id}/link")
def admin_library_link_form(
    request: Request,
    identity: Identity,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    library_id: str,
) -> Response:
    library = _action_library(libraries, library_id)
    if library is None:
        raise StarletteHTTPException(status_code=404)
    return _link_form(request, identity, library)


@router.post("/libraries/{library_id}/link")
def admin_library_link(
    request: Request,
    identity: Identity,
    form: Form,
    connection: Connection,
    settings: Config,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    library_id: str,
) -> Response:
    # Read once; never passed to a template, a log call or an exception.
    link_text = form.pop("link", "")
    library = _action_library(libraries, library_id)
    if library is None:
        raise _library_not_found(identity, "replace_link", library_id)

    def refuse(status_code: int, error: str, outcome: str = "refused") -> Response:
        _audit(identity, "replace_link", library_id, "-", outcome)
        return _link_form(request, identity, library, status_code, error)

    try:
        cipher = _write_cipher(settings, connection)
        if cipher is None:
            return refuse(503, NO_KEY)
        try:
            link = parse_link(link_text)
            with write_lock:
                replace_link(LibraryRepository(connection), cipher, library, link)
        except NoSuchLibraryError:
            raise _library_not_found(identity, "replace_link", library_id) from None
        except ProviderMismatchError as exc:
            return refuse(400, _mismatch_text(exc))
        except LibraryError as exc:
            return refuse(400, _sentence(str(exc)))
        except sqlite3.Error:
            return refuse(503, DB_BUSY, "error")
    except StarletteHTTPException:
        raise
    except Exception as exc:  # last-resort guard: no traceback that could hold the link
        _log_unexpected("replace_link", exc)
        return refuse(500, UNEXPECTED, "error")
    _audit(identity, "replace_link", library_id, "-", "ok")
    return RedirectResponse(f"/admin/libraries/{library_id}?done=relinked", status_code=303)


@router.post("/libraries/{library_id}/accept-sync")
def admin_library_accept_sync(
    request: Request,
    identity: Identity,
    _form: Form,
    connection: Connection,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    library_id: str,
) -> Response:
    library = _action_library(libraries, library_id)
    if library is None:
        raise _library_not_found(identity, "accept_sync", library_id)
    title = f"Accept held sync for {library.name}"
    try:
        with write_lock:
            accept_held_sync(LibraryRepository(connection), library_id)
    except NoSuchLibraryError:
        raise _library_not_found(identity, "accept_sync", library_id) from None
    except NotHeldError:
        _audit(identity, "accept_sync", library_id, "-", "refused")
        return _library_message(request, identity, 409, library, title, NOT_HELD)
    except sqlite3.Error:
        _audit(identity, "accept_sync", library_id, "-", "error")
        return _library_message(request, identity, 503, library, title, DB_BUSY)
    _audit(identity, "accept_sync", library_id, "-", "ok")
    return RedirectResponse(f"/admin/libraries/{library_id}?done=accepted", status_code=303)


def _library_remove_page(
    request: Request,
    identity: AdminIdentity,
    libraries: LibraryRepository,
    library: Library,
    status_code: int = 200,
    error: str | None = None,
) -> Response:
    return _render(
        request,
        identity,
        "library_remove.html",
        "libraries",
        status_code=status_code,
        library=library,
        photos=libraries.photo_counts().get(library.id, 0),
        displays=libraries.display_count(library.id),
        error=error,
    )


@router.get("/libraries/{library_id}/remove")
def admin_library_remove_confirm(
    request: Request,
    identity: Identity,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    library_id: str,
) -> Response:
    library = _action_library(libraries, library_id)
    if library is None:
        raise StarletteHTTPException(status_code=404)
    return _library_remove_page(request, identity, libraries, library)


@router.post("/libraries/{library_id}/remove")
def admin_library_remove(
    request: Request,
    identity: Identity,
    form: Form,
    connection: Connection,
    settings: Config,
    libraries: Annotated[LibraryRepository, Depends(get_library_repository)],
    reference_sync: Annotated[ReferenceSyncState, Depends(get_reference_sync_state)],
    library_id: str,
) -> Response:
    library = _action_library(libraries, library_id)
    if library is None:
        raise _library_not_found(identity, "remove_library", library_id)
    if form.get("confirm", "").strip() != library_id:
        _audit(identity, "remove_library", library_id, "-", "refused")
        return _library_remove_page(request, identity, libraries, library, 400, MISMATCH)
    try:
        with write_lock:
            result = remove_library(
                LibraryRepository(connection), Path(settings.generated_path), library_id
            )
    except NoSuchLibraryError:
        raise _library_not_found(identity, "remove_library", library_id) from None
    except sqlite3.Error:
        _audit(identity, "remove_library", library_id, "-", "error")
        return _library_remove_page(request, identity, libraries, library, 503, DB_BUSY)
    # The overview drops the last poll now; the worker drops the schedule at its next refresh.
    reference_sync.forget(library_id)
    for path in result.cache_left:
        _audit_logger.warning("admin_cache_not_removed: library_id=%s path=%s", library_id, path)
    _audit(identity, "remove_library", library_id, "-", "ok")
    left = "&cache_left=1" if result.cache_left else ""
    return RedirectResponse(f"/admin/libraries?removed={library_id}{left}", status_code=303)


@router.get("/settings")
def admin_settings(
    request: Request,
    identity: Identity,
    settings: Annotated[Settings, Depends(get_settings)],
) -> Response:
    return _render(request, identity, "settings.html", "settings", groups=settings_groups(settings))


@router.get("/static/{name:path}")
def admin_static(name: str) -> FileResponse:
    media_type = STATIC_FILES.get(name)
    if media_type is None:
        raise StarletteHTTPException(status_code=404)
    return FileResponse(
        STATIC_DIR / name,
        media_type=media_type,
        headers={"Cache-Control": STATIC_CACHE_CONTROL},
    )


def forbidden_response(_request: Request, _exc: Exception) -> Response:
    return Response(FORBIDDEN_BODY, status_code=403, media_type="text/html; charset=utf-8")


def form_expired_response(request: Request, exc: Exception) -> Response:
    """The CSRF failure page (403), distinct from the Access denial body (ADR-0015, Q6)."""

    if not isinstance(exc, FormExpiredError):  # registered for this type only
        raise exc
    _audit_logger.info("admin_csrf_failed: path=%s", request.url.path)
    section = "libraries" if exc.back.startswith("/admin/libraries") else "displays"
    return _render(
        request, exc.identity, "form_expired.html", section, status_code=403, back=exc.back
    )


def install_admin(app: FastAPI) -> None:
    """Add /admin to the app: router, response headers, the 403 page and the CSRF page."""

    app.include_router(router)
    app.add_exception_handler(AccessDeniedError, forbidden_response)
    app.add_exception_handler(FormExpiredError, form_expired_response)
    app.add_middleware(
        AdminHeadersMiddleware, enabled=lambda: get_admin_page_settings() is not None
    )
