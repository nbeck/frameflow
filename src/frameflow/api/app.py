"""Package marker. SPDX-License-Identifier: Apache-2.0"""

import sqlite3
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI

from frameflow.api.admin.routes import install_admin
from frameflow.api.dependencies import (
    check_display_sources,
    get_database_connection,
    get_display_image_cache,
    get_prefetcher,
    get_reference_fetcher,
    get_request_budget,
)
from frameflow.api.health import router as health_router
from frameflow.api.routes import display_router, photos_router, system_router
from frameflow.config import (
    Settings,
    admin_page_settings,
    link_key,
    load_settings,
    public_base_url_malformed,
    validate_settings,
)
from frameflow.config.loader import PUBLIC_BASE_URL
from frameflow.infrastructure.logging import configure_logging, get_logger
from frameflow.security.link_crypto import cipher_from_key
from frameflow.security.stored_links import verify_stored_links
from frameflow.services.photo_service import write_lock
from frameflow.services.reference_fetch import get_apple_pause
from frameflow.storage import ApplePauseStore, LibraryRepository
from frameflow.workers import (
    ReferenceSyncWorker,
    SyncLoop,
    get_reference_sync_state,
    reference_worker_decision,
    sweep_revoked_caches,
)
from frameflow.workers.sync import get_shared_scheduler

_logger = get_logger("frameflow.api")


def start_reference_worker(settings: Settings, references: int) -> ReferenceSyncWorker | None:
    """Start the reference sync worker if it may run, logging one INFO line either way.

    With FRAMEFLOW_REFERENCE_SYNC_ENABLED=false, no FRAMEFLOW_LINK_KEY or no reference
    library, nothing is started and no Apple call is ever made.
    """

    start, reason = reference_worker_decision(settings, references)
    key = link_key(settings)
    if not start or key is None:
        _logger.info("Reference sync worker not started: %s", reason)
        return None
    worker = ReferenceSyncWorker(
        database_path=Path(settings.database_path),
        cipher=cipher_from_key(key),
        cache=get_display_image_cache(),
        interval_seconds=settings.reference_sync_interval_seconds,
        state=get_reference_sync_state(),
        pause=get_apple_pause(),  # shared with display fetches
        budget=get_request_budget(),  # counts display fetches too
    )
    worker.start()
    _logger.info(
        "Reference sync worker started (libraries=%d, interval=%ds)",
        references,
        settings.reference_sync_interval_seconds,
    )
    return worker


def _prepare_reference_caches(settings: Settings, connection: sqlite3.Connection) -> None:
    """RM7b: with FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0 remove every reference cache folder
    (rows, links, photos and history stay, so raising the cap resumes polling); otherwise
    sweep the folders of revoked libraries. The default (local) library is never touched."""

    repository = LibraryRepository(connection)
    cache = get_display_image_cache()
    if settings.max_reference_libraries != 0:
        sweep_revoked_caches(repository, cache)
        return
    removed = sum(cache.remove_library(item.id) for item in repository.reference_libraries())
    _logger.info(
        "reference mode is off (FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0): "
        "removed %d reference cache folder(s); libraries, links, photos and history kept",
        removed,
    )


def log_admin_page(settings: Settings) -> None:
    """ADR-0015, amended in AD1: one line saying whether /admin is on.

    A missing or malformed admin setting turns /admin off (WARNING if malformed, INFO if
    missing); it never stops startup. The line names the setting, never its value.
    """

    admin = admin_page_settings(settings)
    if admin.settings is not None:
        _logger.info("admin page: on (%s)", admin.reason)
    elif admin.malformed:
        _logger.warning("admin page: off (%s)", admin.reason)
    else:
        _logger.info("admin page: off (%s)", admin.reason)
    if public_base_url_malformed(settings):
        _logger.warning(
            "%s must be https://<host> with no path; ignored (display URLs on /admin use "
            "the page's own address)",
            PUBLIC_BASE_URL,
        )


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
    # ADR-0014: fail closed before the first request if a stored link cannot be decrypted.
    connection = get_database_connection()
    references = verify_stored_links(settings, connection)
    if references:
        _logger.info("reference libraries=%d, stored links verified", references)
    # A display_id in both sources fails startup; the error names IDs only.
    env_displays, table_displays = check_display_sources(settings, connection)
    if settings.auth_disabled:
        _logger.warning("auth=DISABLED: every route is open (FRAMEFLOW_AUTH_DISABLED=true)")
    else:
        _logger.info(
            "auth=enabled displays=%d (env=%d, table=%d)",
            env_displays + table_displays,
            env_displays,
            table_displays,
        )
        if env_displays + table_displays == 0:
            _logger.warning(
                "No display tokens configured: every display request will get 401 "
                "(set FRAMEFLOW_DISPLAY_TOKENS or run frameflow admin display add)"
            )
    log_admin_page(settings)
    app.state.started_monotonic = time.monotonic()
    # RM7a: a pause Apple asked for survives a restart. Before the worker or any display
    # request can call Apple.
    get_apple_pause().attach_store(ApplePauseStore(Path(settings.database_path)))
    # Before the sync loop starts and before the first request (uvicorn serves none until
    # lifespan startup returns).
    moved = get_display_image_cache().move_legacy_files()
    if moved:
        _logger.info("Display cache moved to per-library folders: moved=%d", moved)
    _prepare_reference_caches(settings, connection)
    sync_loop: SyncLoop | None = None
    if settings.sync_enabled:
        scheduler = get_shared_scheduler(settings, get_database_connection())
        sync_loop = SyncLoop(scheduler=scheduler, interval_seconds=settings.sync_interval_seconds)
        sync_loop.start()
    # Its own thread and its own connection; never the shared one above (ADR-0014, RM5c).
    reference_worker = start_reference_worker(settings, references)
    # The Add album page says "restart to sync" only when this is False (AD3a, Q3).
    app.state.reference_worker_running = reference_worker is not None
    try:
        yield
    finally:
        _logger.info("FrameFlow shutting down")
        if reference_worker is not None:
            reference_worker.stop()
        # The prefetcher before the fetcher: its queued jobs would call the fetcher.
        prefetcher = get_prefetcher() if get_prefetcher.cache_info().currsize else None
        if prefetcher is not None:
            prefetcher.close()
        fetcher = get_reference_fetcher() if get_reference_fetcher.cache_info().currsize else None
        if fetcher is not None:
            fetcher.close()
        scan_stopped = sync_loop.stop() if sync_loop is not None else True
        # Closing the last connection moves the WAL into the database file, so a stopped
        # container leaves one self-contained file (ADR-0016). Not under a scan that is
        # still reading: SQLite then recovers the WAL at the next start.
        if scan_stopped:
            with write_lock:
                connection.close()
        else:
            _logger.warning("Database left open at shutdown: a scan is still running")


def create_app() -> FastAPI:
    """Create and configure the FrameFlow API application."""

    app = FastAPI(title="FrameFlow", lifespan=lifespan)

    app.include_router(health_router)
    app.include_router(display_router)
    app.include_router(photos_router)
    app.include_router(system_router)
    install_admin(app)

    return app


app = create_app()
