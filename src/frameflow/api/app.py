"""Package marker. SPDX-License-Identifier: Apache-2.0"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from frameflow.api.dependencies import get_database_connection, get_display_image_cache
from frameflow.api.health import router as health_router
from frameflow.api.routes import display_router, photos_router, system_router
from frameflow.config import load_settings, parse_display_tokens, validate_settings
from frameflow.infrastructure.logging import configure_logging, get_logger
from frameflow.security.stored_links import verify_stored_links
from frameflow.workers import SyncLoop
from frameflow.workers.sync import get_shared_scheduler

_logger = get_logger("frameflow.api")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging()
    settings = load_settings()
    validate_settings(settings)
    _logger.info(
        "FrameFlow starting (environment=%s, library=%s, database=%s, sync_enabled=%s)",
        settings.environment,
        settings.photo_library,
        settings.database_path,
        settings.sync_enabled,
    )
    display_count = len(parse_display_tokens(settings))
    if settings.auth_disabled:
        _logger.warning("auth=DISABLED: every route is open (FRAMEFLOW_AUTH_DISABLED=true)")
    else:
        _logger.info("auth=enabled displays=%d", display_count)
        if display_count == 0:
            _logger.warning(
                "No display tokens configured: every display request will get 401 "
                "(set FRAMEFLOW_DISPLAY_TOKENS)"
            )
    # ADR-0014: fail closed before the first request if a stored link cannot be decrypted.
    references = verify_stored_links(settings, get_database_connection())
    if references:
        _logger.info("reference libraries=%d, stored links verified", references)
    # Before the sync loop starts and before the first request (uvicorn serves none until
    # lifespan startup returns).
    moved = get_display_image_cache().move_legacy_files()
    if moved:
        _logger.info("Display cache moved to per-library folders: moved=%d", moved)
    sync_loop: SyncLoop | None = None
    if settings.sync_enabled:
        scheduler = get_shared_scheduler(settings, get_database_connection())
        sync_loop = SyncLoop(scheduler=scheduler, interval_seconds=settings.sync_interval_seconds)
        sync_loop.start()
    try:
        yield
    finally:
        _logger.info("FrameFlow shutting down")
        if sync_loop is not None:
            sync_loop.stop()


def create_app() -> FastAPI:
    """Create and configure the FrameFlow API application."""

    app = FastAPI(title="FrameFlow", lifespan=lifespan)

    app.include_router(health_router)
    app.include_router(display_router)
    app.include_router(photos_router)
    app.include_router(system_router)

    return app


app = create_app()
