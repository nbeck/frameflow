# SPDX-License-Identifier: Apache-2.0
"""The /admin router (ADR-0015): Access-protected, read-only pages and their static files."""

import time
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
from frameflow.api.admin.pages import settings_groups
from frameflow.api.admin.security import AdminHeadersMiddleware
from frameflow.api.admin.timefmt import format_duration, format_time
from frameflow.api.dependencies import (
    get_admin_page_settings,
    get_settings,
    require_admin_identity,
)
from frameflow.config import Settings
from frameflow.security.access_jwt import AccessDeniedError, AdminIdentity
from frameflow.storage.schema import SCHEMA_VERSION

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
NAV = (("settings", "Settings", "/admin/settings"),)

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


@router.get("")
def admin_home() -> RedirectResponse:
    # Overview comes in AD1b; until then the home page is Settings.
    return RedirectResponse("/admin/settings", status_code=303)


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
