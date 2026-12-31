# Changelog

All notable changes to FrameFlow will be documented in this file.

The format is based on Keep a Changelog. FrameFlow follows Semantic Versioning starting with its next major version. Releases in the 1.x series may include breaking changes; each one is listed under **Breaking**, with steps under **Upgrade notes**.

## [Unreleased]

### Added

- Database schema v7, the storage base for reference mode (ADR-0013, ADR-0014): a `libraries`
  table with a seeded `default` local library, a `displays` table (one library per display,
  token stored as a SHA-256 hash), a single-row `apple_pause` table, and
  `photos.provider_asset_id` with a unique index per library. Nothing reads these yet; current
  behavior is unchanged.
- `Library` domain model (replaces the unused placeholder) with the library ID rule
  `^[a-z0-9-]{1,32}$`, and `LibraryRepository` (get, list, add, delete; the default library
  cannot be deleted).
- Legacy shared albums (issue #157, ADR-0013 "Legacy provider `ss`"). `library add` now
  accepts an older `https://www.icloud.com/sharedalbum/#…` link and stores the library with
  provider `ss`; the owner no longer has to upgrade the album. Every poll lists the album
  in full with one request. Videos are skipped. A library keeps its provider: `set-link` refuses a link of the other
  form. No schema change.
- The admin page's Overview warns when the database can't save changes (the same checks as
  `/health`), and when a display that normally shows photos at this time of day has had none
  for 1 hour (issue #197). The page also loads while the database is locked.

### Changed

- Database schema v11 (issue #146, RM8): `photos.content_hash` is renamed `photo_key`, with
  its index (`idx_photos_photo_key`) and `photo_history`'s foreign key. Reference photos store
  a provider-scoped ID there, not a content hash. No behavior change. The first start
  migrates v10 to v11 after writing `<database>.v10.bak`; to roll back, restore that backup
  and run the previous image together.
- The database now runs in SQLite's WAL mode (issue #197, ADR-0016), so a read no longer blocks
  a save. While FrameFlow runs there are `-wal` and `-shm` files next to the database; a clean
  stop removes them. No schema change. Backups FrameFlow writes (`.bak`) are single files.
- `GET /health` now checks that the database can take a write, and returns `503`
  `{"status": "unavailable"}` when it cannot, or when every write by the server has failed for
  at least 60 seconds (issue #197). It was `200` whenever the process
  was alive.
- An older `www.icloud.com/sharedalbum` link is no longer refused with an Upgrade Album
  message. A legacy link whose album code is missing or not valid gets one fixed message
  asking for the full link again. The album owner notice and security guide match.

### Fixed

- A failed database write can no longer stop photo serving until a restart (issue #197). A
  local scan's write and a reference sync's commit could fail at the same moment and leave both
  connections holding a lock the other needed: every display request then returned `500`. Every
  write now rolls back when it fails, and local scans take the same write lock as displays and
  the admin page.
- Legacy shared albums (`ss`) are no longer emptied by FrameFlow's own polls (issue #157).
  FrameFlow sent a `streamCtag` to ask whether an album had changed. After such a request,
  Apple served the album as empty until its owner turned sharing off and on. FrameFlow now
  never sends a `streamCtag` and does not store one; a stored one from an earlier build is
  ignored. Every poll is one full listing (about 15 to 25 seconds of Apple's server time).
  See ADR-0013, "Never send a streamCtag".
- Reference sync now removes a photo that was removed from a shared album. Apple keeps the
  removed photo's records in the listing with `isDeleted` or `isExpunged` set to 1; FrameFlow
  treated them as present. Flagged records now count as removed, in listings, lookups and
  image fetches.

### Upgrade notes

- **Legacy albums.** An album that already went empty stays empty after the upgrade. Upgrade
  first, then ask the owner to turn sharing off and on in Photos; if that gives a new link,
  run `library set-link`. Do not run `accept-sync` for it. Steps:
  `docs/operations/reference-mode.md`, "A legacy album that went empty".
- **WAL mode.** Restoring a database backup must now also move aside `frameflow.db-wal`,
  `-shm` and `-journal`; the steps in `docs/operations.md` and the deploy guide do this. Going
  back to the previous image needs no database change.
- **Schema v7.** The first start on this version migrates the database from v6 to v7 and
  first writes a backup to `<database>.v6.bak`. To roll back, stop FrameFlow, restore that
  backup and run the previous image.

## [1.2.0] - 2026-12-02

### Breaking

- Authentication is required by default (ADR-0011). FrameFlow does not start without
  `FRAMEFLOW_ADMIN_TOKEN` unless `FRAMEFLOW_AUTH_DISABLED=true` is set. Admin routes (`/sync`,
  `/config`, `/status`, `/photos`, `/photos/{photo_id}/thumbnail`, `/photos/next`) need
  `Authorization: Bearer <admin token>`. Display routes need the display's own token from
  `FRAMEFLOW_DISPLAY_TOKENS`, and unlisted display IDs get `401`. `/health` stays open.

### Added

- Display tokens (`FRAMEFLOW_DISPLAY_TOKENS`, `display_id=token` pairs) sent as `?token=` or a
  Bearer header, and an admin token (`FRAMEFLOW_ADMIN_TOKEN`), compared in constant time. Every
  authentication failure returns the same `401 {"detail": "Missing or invalid token."}`.
- `GET /displays/{display_id}/photo.jpg`, the same image as `/photo`, for DAKboard's
  `.jpg` URL requirement.
- Token values are redacted (`token=REDACTED`) from uvicorn's access log.
- The display endpoint (`GET /displays/{display_id}/photo`) serves a display JPEG for every
  source format (JPEG, PNG, WebP, HEIC/HEIF): longest edge at most `FRAMEFLOW_DISPLAY_MAX_EDGE`
  (default 1920) with EXIF orientation applied. JPEGs are cached under
  `FRAMEFLOW_GENERATED_PATH` (default `data/generated`, must be outside the photo library) and
  regenerated if deleted. Originals are never modified. `X-Photo-Id` and `Cache-Control` are
  unchanged.
- `GET /status` reports `display_failures`: photos that could not be decoded for display
  (`photo_id`, `source_path`, `error`). Additive field.
- HEIC/HEIF photos (for example an iPhone library) now sync and enter rotation. Decoding uses
  the new `pillow-heif` dependency. Thumbnails for HEIC photos are returned as JPEG.
- `GET /status` reports files the last sync could not open: `last_sync_photos_skipped` (count)
  and `last_sync_skipped_files` (up to 10 entries with `source_path` and `error`). Both fields
  are additive; existing fields are unchanged.
- Operations: third-party licensing note for the libraries bundled with `pillow-heif`
  (`docs/operations/deployment.md`).

### Changed

- Database schema v6 (ADR-0012): `photos.source_path` can be empty for a photo whose path now
  holds different content; it keeps its ID and display history. The migration runs at
  startup, rebuilds the `photos` table without changing any photo ID or display event, and
  first backs up the database to `<database>.v5.bak` (never overwritten). Migrations are
  forward-only; rollback means restoring that backup (`docs/operations.md`).
- Schema migrations run one step at a time and stamp each step's own version, so a v4
  database migrates through v5 to v6.
- `/photos/{photo_id}/thumbnail` sends `Cache-Control: private, max-age=86400, immutable`
  (was `public`), so shared caches do not store a token-protected response.
- `/photos/next` is marked deprecated in OpenAPI. It still works, with the admin token.
- The development `docker-compose.yml` sets `FRAMEFLOW_AUTH_DISABLED=true`, publishes the port
  on `127.0.0.1` only, and mounts `./data` at `/app/data`.
- Docker image: declares `VOLUME /app/data`, owned by the `frameflow` user, so the default
  database (`data/frameflow.db`) and generated files (`data/generated`) are writable in the
  container. Mount persistent storage there (`docs/operations/deployment.md`).
- The display endpoint sends `Content-Disposition: inline` (it was `attachment`).
- The display endpoint and `GET /photos/next` skip a photo whose file is missing (marking it
  unavailable) and serve the next eligible photo. The display endpoint also skips photos that
  cannot be decoded. They answer 503 / 404 only when no photo can be served; the display
  endpoint no longer returns `404 Photo file not found`.
- Docker image: Python 3.12 → 3.14 (`python:3.14-slim`). The image now installs the exact
  dependency versions in `uv.lock` with uv, in a two-stage build that keeps uv out of the
  final image. It still runs as the non-root `frameflow` user with the same HEALTHCHECK.
- CI installs from `uv.lock` (`uv sync --locked`) instead of resolving the newest versions
  with pip, and tests Python 3.12, 3.13 and 3.14.
- The Docker workflow builds linux/amd64 and linux/arm64, and smoke-tests the amd64 image
  (healthy, non-root user, image size).
- Dependabot updates Python dependencies through the `uv` ecosystem, so its PRs update
  `uv.lock`.
- Dependabot also opens PRs for pre-commit hook revisions (`pre-commit` ecosystem). The pre-commit ruff and black hooks match the versions in `uv.lock`, and the ruff hook id is now `ruff-check`.
- GitHub Actions: `actions/checkout` v7, `actions/setup-python` v7,
  `docker/setup-buildx-action` v4, `docker/build-push-action` v7 (Node 24 runtimes).
- Operations: `docs/operations/deployment.md` names the Docker image as the supported
  runtime.
- Documentation: `ROADMAP.md`, `README.md` and `CLAUDE.md` reconciled with the repository (#107),
  `CLAUDE.md` aligned with ADR-0012 and chained migrations, and `AGENTS.md` added for Codex.

### Fixed

- Sync no longer fails when two library files have identical content (#114). The shortest
  path keeps the photo (ties broken alphabetically, whatever the discovery order), and the
  others are reported in `GET /status` as skipped with
  `DuplicateContent: same content as <path>`. If the kept file is removed, the next sync
  moves the photo to a remaining copy with the same ID and history.
- Renaming or moving a photo no longer fails every later sync. The photo keeps its ID and
  display history, and its path moves to the new file.
- A file that conflicts with another stored photo is skipped and reported as
  `PhotoConflictError` instead of ending the sync. Database failures not tied to one file
  still fail the sync.
- Editing a displayed photo in place no longer makes sync skip it as `PhotoConflictError`
  on every run (#116). The edited file is stored as a new photo, so the display endpoint
  serves a fresh display JPEG instead of the old image, and the photo is shown next. A
  deleted photo's file name reused by a different photo now syncs and enters rotation with a
  clean history.
- Two photos that swap file names, a cycle of renames, and a photo moving onto the path of an
  older, unavailable photo now sync without `PhotoConflictError`, keeping each photo's ID and
  display history (#117).

### Upgrade notes

- **Tokens are required.** FrameFlow fails closed: it does not start without
  `FRAMEFLOW_ADMIN_TOKEN` (admin routes) and, for each display, a `display_id=token` pair in
  `FRAMEFLOW_DISPLAY_TOKENS`. Set `FRAMEFLOW_AUTH_DISABLED=true` only to opt out on a trusted
  network.
- **Display URLs must carry `?token=`.** Update each display client (for example DAKboard) to
  `/displays/<display_id>/photo.jpg?token=<display token>`. Without it the response is `401`.
- **The first start migrates the database from v5 to v6** and writes `<db>.v5.bak` (for example
  `data/frameflow.db.v5.bak`) first. Rollback means restoring that backup and the previous image
  together; see [Migrations and rollback](docs/operations.md#migrations-and-rollback).
- **`httpx` is no longer a runtime dependency.** It was unused at runtime; the test client
  needs `httpx2`, which is now a dev dependency only.

## [1.1.0] - 2026-06-30

### Added

- Display endpoint: `GET /displays/{display_id}/photo` serves photos to named display clients
  with per-display rotation history, `Cache-Control: no-store` headers, and `X-Photo-Id`
  response header. Display ID must match `[a-zA-Z0-9_-]{1,64}`.
- Cache-Control headers (`no-store, max-age=0`) added to all photo-serving endpoints.
- Operations: security posture guide covering LAN deployment, threat model, and reverse
  proxy configuration (`docs/operations/security.md`).
- Operations: DAKboard setup guide with display ID selection, curl validation, multi-display
  examples, and troubleshooting steps (`docs/operations/display-setup.md`).
- Architecture: DAKboard integration doc updated to reflect the implemented endpoint contract.
- ADR-0010: Display client architecture decision record.

### Fixed

- SQLite connection raised `ProgrammingError` when used from FastAPI's thread pool. Added
  `check_same_thread=False` to `initialize_database` so the shared connection works correctly
  across threads.
- Display endpoint always returned the same photo (lexicographically first hash). Two
  compounding bugs: (1) `LeastRecentlyDisplayedPolicy` dict comprehension used the oldest
  `displayed_at` for a repeated `photo_id` rather than the most recent, causing concurrently
  duplicated history entries to lock in a single photo permanently; (2) `PhotoService.
  get_next_photo` had no concurrency guard, allowing a TOCTOU race where concurrent requests
  all read empty history and selected the same photo. Fixed with a first-occurrence dict build
  and a module-level `threading.Lock`.

## [1.0.0] - 2026-06-29

### Added

- Local filesystem photo library provider with recursive discovery and hidden-file filtering.
- SHA-256 content hashing for stable photo identity across renames and moves.
- SQLite persistence with schema versioning and forward migrations.
- Photo availability tracking: files removed from disk are marked unavailable and restored automatically on reappearance.
- Least-recently-displayed rotation engine with per-client display history.
- REST API: `GET /health`, `GET /status`, `GET /config`, `POST /sync`, `GET /photos`, `GET /photos/next`, `GET /photos/{photo_id}/thumbnail`.
- Pydantic response models and accurate OpenAPI schema for all endpoints.
- Background scheduled sync loop with configurable interval and wait-first behavior.
- Manual sync endpoint with concurrency protection (409 on conflict).
- Structured stdout logging with key=value format and configurable log level.
- Operations runbook covering configuration, startup, sync, API reference, database, and logging.
- Release process documentation.
- Initial repository scaffold, documentation structure, governance and contribution files.
- CI on Python 3.12 and 3.13 (Ruff, Black, MyPy, Pytest).
