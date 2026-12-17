# SPDX-License-Identifier: Apache-2.0
"""The /admin router (ADR-0015): Access-protected, read-only pages and their static files."""

import time
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, PackageLoader, StrictUndefined
from starlette.exceptions import HTTPException as StarletteHTTPException

from frameflow import __version__
from frameflow.api.admin.pages import (
    NOT_SEEN_AFTER,
    display_counts,
    display_views,
    library_detail,
    library_views,
    overview,
    settings_groups,
)
from frameflow.api.admin.security import AdminHeadersMiddleware
from frameflow.api.admin.timefmt import format_duration, format_time
from frameflow.api.dependencies import (
    AuthConfig,
    get_admin_page_settings,
    get_auth_config,
    get_display_failures,
    get_display_image_cache,
    get_display_repository,
    get_history_repository,
    get_library_repository,
    get_reference_sync_state,
    get_request_budget,
    get_settings,
    require_admin_identity,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.history import RotationHistoryRepository
from frameflow.security.access_jwt import AccessDeniedError, AdminIdentity
from frameflow.services.reference_fetch import ApplePause, get_apple_pause
from frameflow.services.request_budget import RequestBudget
from frameflow.services.status import library_summaries
from frameflow.storage import DisplayRepository, LibraryRepository
from frameflow.storage.schema import SCHEMA_VERSION
from frameflow.workers.reference_sync import ReferenceSyncState

STATIC_DIR = Path(__file__).parent / "static"
STATIC_CACHE_CONTROL = "private, max-age=604800"
# The only files /admin/static serves; anything else is 404.
STATIC_FILES = {
    "admin.css": "text/css; charset=utf-8",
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
    request: Request, identity: AdminIdentity, name: str, section: str, **context: object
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
            **context,
        },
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
        # Environment display ids only: the tokens stay in AuthConfig.
        self.displays = display_views(
            displays.list(),
            sorted(auth.display_tokens),
            self.library_rows,
            history.last_seen_by_client(),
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


Data = Annotated[PageData, Depends()]


@router.get("")
def admin_overview(
    request: Request,
    identity: Identity,
    data: Data,
    failures: Annotated[DisplayFailures, Depends(get_display_failures)],
) -> Response:
    page = overview(
        data.libraries, data.displays, data.pause.ends_at(), len(failures.snapshot()), data.now
    )
    return _render(request, identity, "overview.html", "overview", page=page)


@router.get("/libraries")
def admin_libraries(request: Request, identity: Identity, data: Data) -> Response:
    return _render(request, identity, "libraries.html", "libraries", libraries=data.libraries)


@router.get("/libraries/{library_id}")
def admin_library(
    request: Request,
    identity: Identity,
    data: Data,
    settings: Annotated[Settings, Depends(get_settings)],
    library_id: str,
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
    return _render(request, identity, "library.html", "libraries", detail=detail)


@router.get("/displays")
def admin_displays(request: Request, identity: Identity, data: Data) -> Response:
    return _render(request, identity, "displays.html", "displays", displays=data.displays)


@router.get("/displays/{display_id}")
def admin_display(request: Request, identity: Identity, data: Data, display_id: str) -> Response:
    view = next((row for row in data.displays if row.id == display_id), None)
    if view is None:
        raise StarletteHTTPException(status_code=404)
    served = data.served_since(display_id, data.now - NOT_SEEN_AFTER)
    return _render(
        request, identity, "display.html", "displays", display=view, served_last_24h=served
    )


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


def install_admin(app: FastAPI) -> None:
    """Add /admin to the app: router, response headers and the single 403 page."""

    app.include_router(router)
    app.add_exception_handler(AccessDeniedError, forbidden_response)
    app.add_middleware(
        AdminHeadersMiddleware, enabled=lambda: get_admin_page_settings() is not None
    )
