# Operations Runbook

This page is the primary operational guide for running FrameFlow locally in production.
Everything documented here reflects the current implementation.

---

## Prerequisites

- Python 3.12 or later
- [uv](https://docs.astral.sh/uv/) for dependency management

Install dependencies:

```bash
uv sync
```

---

## Configuration

FrameFlow is configured entirely through environment variables with the `FRAMEFLOW_` prefix.
Variables are loaded from a `.env` file in the working directory and from the process environment.
Environment variables take precedence over `.env` values.

Copy the example file and edit it for your environment:

```bash
cp .env.example .env
```

### Settings reference

| Variable | Default | Description |
|---|---|---|
| `FRAMEFLOW_ENVIRONMENT` | `development` | Environment label (e.g. `production`) |
| `FRAMEFLOW_HOST` | `127.0.0.1` | Host address passed to uvicorn when starting via `uv run frameflow` |
| `FRAMEFLOW_PORT` | `8000` | Port passed to uvicorn when starting via `uv run frameflow` |
| `FRAMEFLOW_PHOTO_LIBRARY` | `photos` | Path to the photo library directory. **Must exist before startup.** |
| `FRAMEFLOW_DATABASE_PATH` | `data/frameflow.db` | Path to the SQLite database file. The parent directory is created automatically. |
| `FRAMEFLOW_LOG_LEVEL` | `INFO` | Python log level: `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `FRAMEFLOW_SYNC_ENABLED` | `false` | Start the background scheduled sync loop on startup |
| `FRAMEFLOW_SYNC_INTERVAL_SECONDS` | `300` | Seconds between scheduled sync runs. Must be greater than 0. |

### Sample `.env` for local production

```bash
FRAMEFLOW_ENVIRONMENT=production
FRAMEFLOW_PHOTO_LIBRARY=/srv/photos
FRAMEFLOW_DATABASE_PATH=/srv/frameflow/frameflow.db
FRAMEFLOW_LOG_LEVEL=INFO
FRAMEFLOW_SYNC_ENABLED=true
FRAMEFLOW_SYNC_INTERVAL_SECONDS=300
```

---

## Starting the server

The preferred startup command reads `FRAMEFLOW_HOST` and `FRAMEFLOW_PORT` from settings:

```bash
uv run frameflow
```

This is equivalent to running `python -m frameflow` with the package installed.

**Lower-level alternative** (bypasses `FRAMEFLOW_HOST` and `FRAMEFLOW_PORT` — host and port must
be supplied as CLI flags):

```bash
uv run uvicorn frameflow.api.app:app --host 127.0.0.1 --port 8000
```

For development with auto-reload (also bypasses settings for host/port):

```bash
uv run uvicorn frameflow.api.app:app --reload
```

### What happens at startup

1. Settings are loaded from `.env` and the environment.
2. Settings are validated — startup fails with `ConfigurationError` if `FRAMEFLOW_PHOTO_LIBRARY`
   does not exist or is not a directory.
3. The SQLite database is initialized: the schema is applied and any pending migrations are run.
   The database file and its parent directory are created automatically if they do not exist.
4. If `FRAMEFLOW_SYNC_ENABLED=true`, a background sync thread (`frameflow-sync-loop`) is started.
5. The API begins accepting requests.

On shutdown, the sync loop is signalled to stop and joined with a 5-second timeout.

---

## Photo library

Point `FRAMEFLOW_PHOTO_LIBRARY` at any directory on the local filesystem. FrameFlow
recursively scans it for image files.

**Supported formats:** `.jpg`, `.jpeg`, `.png`, `.webp`, `.heic`, `.heif` (case-insensitive)

**Skipped automatically:**
- Any file or directory whose path contains a component starting with `.` (hidden files)
- Non-file entries (directories, symlinks to directories)
- Files with unsupported extensions

Original files are never modified. FrameFlow only reads them.

---

## Synchronization

Sync reconciles the photo library on disk with the database.

### Manual sync

Trigger a single sync run immediately:

```bash
curl -X POST -H "Authorization: Bearer $FRAMEFLOW_ADMIN_TOKEN" http://localhost:8000/sync
```

The request is synchronous — it blocks until the scan completes and returns the result:

```json
{
  "status": "ok",
  "photos_processed": 42,
  "sync_completed_at": "2026-06-29T12:00:00+00:00"
}
```

Returns `409 Conflict` if a sync is already in progress.
Returns `500 Internal Server Error` if an unexpected error occurs during the sync.

### Scheduled sync

Set `FRAMEFLOW_SYNC_ENABLED=true` to start an automatic background loop.
The loop **waits one full interval before its first run** — it does not sync immediately on startup.

```bash
FRAMEFLOW_SYNC_ENABLED=true
FRAMEFLOW_SYNC_INTERVAL_SECONDS=300   # 5 minutes
```

If a scheduled run starts while another sync is already running (e.g. triggered manually),
it is silently skipped and the loop continues on schedule.

### What sync does

1. Discovers all supported image files under `FRAMEFLOW_PHOTO_LIBRARY`.
2. Extracts metadata (dimensions, format, content hash) from each file.
3. Processes files in path order: shortest path first, ties broken alphabetically. The order
   does not depend on how the provider discovered the files.
4. Upserts each photo into the database. A photo is identified by its content hash, and a
   stored photo's hash never changes (ADR-0012):
   - A stored photo with the same hash is updated in place and its path moves to the new
     file. A renamed or moved photo keeps its ID and display history. This also covers two
     photos that swapped names, or a cycle of renames.
   - **Different content at a stored path** (a file edited in place, or a deleted photo's
     name reused by a different photo) is a new photo with its own ID and no display history,
     so it is shown next. The old photo is deleted if it was never displayed. If it was
     displayed, it is kept with no path and out of rotation, so it gets its ID and history
     back if its content reappears (for example, an edit is reverted).
   - Otherwise the photo is inserted as new.
5. **Duplicate content:** when several files hold the same bytes, the first in that order
   keeps the photo (so `IMG_0412.jpg` wins over `IMG_0412 copy.jpg`). The others are skipped
   and reported in `/status` with the error `DuplicateContent: same content as <path>`. If
   the kept file is removed, the next sync moves the photo to the remaining copy, with the
   same ID and history.
6. A file that raises an `OSError` during metadata extraction, or whose write the database
   rejects (`PhotoConflictError`, not expected in normal operation), is skipped with a
   warning. The rest of the sync continues normally. Database failures
   that are not tied to one file (for example a locked or read-only database) still fail the
   sync.
7. Files that were previously in the database but are no longer found on disk are marked
   `available=false`. A path that is now a skipped duplicate counts as no longer found.
   These photos are retained in the database but excluded from photo rotation and the
   `/photos` listing. If the files reappear in a later sync, they are restored to available
   automatically.

### Reference libraries and the anomaly guard

Reference libraries (ADR-0013) are synchronized from their provider, not from disk. Nothing
polls them yet: the background worker arrives in RM5c. Each poll applies one listing to one
library, under these rules:

- A listing that would remove more than half of the library's available photos is **held**:
  nothing is applied, the provider position is not advanced, the library shows
  `degraded` / `anomaly` in `frameflow admin library list`, and one warning is logged. The
  check is repeated on every poll, so a held listing clears itself if the album recovers.
- If the removals are intended (the album owner really deleted most photos), accept them
  once: `docker compose exec frameflow frameflow admin library accept-sync <slug>`. The
  next poll applies the listing, and later polls are guarded again.
- A provider throttle sets the library to `throttled` with the time it may retry. A revoked
  link sets `degraded` / `link_revoked`; replace it with `frameflow admin library set-link`.
- After each applied poll, display cache files of changed or removed photos are deleted.

---

## API endpoints

All endpoints return JSON unless otherwise noted. Every endpoint except `/health` requires a
token (ADR-0011): the admin token as `Authorization: Bearer <token>`, or a display token on
`/displays/...`. A missing or invalid token returns `401` with
`{"detail": "Missing or invalid token."}`. See [Security Operations](operations/security.md).
`/photos/next` is deprecated; display clients use `/displays/{display_id}/photo.jpg`.

### Health

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Returns `{"status": "ok"}`. Always succeeds while the process is alive. |

### System

| Method | Path | Description |
|---|---|---|
| `GET` | `/status` | Library path, existence, photo count, and current sync state |
| `GET` | `/config` | Active configuration: environment, log level, library path, supported extensions |
| `POST` | `/sync` | Trigger an immediate sync. Returns `409` if already running. |

#### `GET /status` example response

```json
{
  "status": "ok",
  "library_path": "/srv/photos",
  "library_exists": true,
  "photo_count": 312,
  "last_sync_completed_at": "2026-06-29T12:00:00+00:00",
  "last_sync_photos_processed": 312,
  "last_sync_photos_skipped": 1,
  "last_sync_skipped_files": [
    {"source_path": "/srv/photos/2026/IMG_0412.HEIC", "error": "UnidentifiedImageError"}
  ],
  "sync_running": false
}
```

`last_sync_completed_at`, `last_sync_photos_processed` and `last_sync_photos_skipped` are `null`
until the first sync completes, and `last_sync_skipped_files` is `[]`.

`last_sync_photos_skipped` counts every file the most recent sync discovered but did not
store: files it could not open, duplicates, and conflicts. `last_sync_skipped_files` lists up
to 10 of them (the last ones in sync order), each with its path and the exception type, or
`DuplicateContent: same content as <path>` for a duplicate. A skipped file is retried on the
next sync. The log line
`Skipping file during sync` carries the full traceback.
Sync state is in-memory and resets to `null` on process restart.

#### `GET /config` example response

```json
{
  "environment": "production",
  "log_level": "INFO",
  "library_path": "/srv/photos",
  "supported_extensions": [".heic", ".heif", ".jpeg", ".jpg", ".png", ".webp"]
}
```

### Photos

| Method | Path | Description |
|---|---|---|
| `GET` | `/photos` | List all available photos with `id` and `source_path` |
| `GET` | `/photos/next?client_id=<str>` | Deprecated. Serve the next original photo file for a client |
| `GET` | `/photos/{photo_id}/thumbnail` | Serve a 400×400 JPEG thumbnail |

#### `GET /photos/next`

`client_id` must be a non-blank string identifying the display client (e.g. a DAKboard instance
identifier). FrameFlow tracks display history per client to avoid repeating photos.

Returns the raw image file directly (not JSON) with the appropriate `Content-Type`.

**Error responses:**

| Status | Condition |
|---|---|
| `422` | `client_id` is missing or blank |
| `404` | No available photos in the library |
| `404` | Photo exists in the database but the source file is no longer on disk |

#### `GET /photos/{photo_id}/thumbnail`

`photo_id` is the `id` of the photo (returned by `GET /photos`).
Returns a JPEG image regardless of the original format.
Thumbnail dimensions are constrained to 400×400 pixels while preserving aspect ratio.

**Error responses:**

| Status | Condition |
|---|---|
| `404` | `photo_id` not found in the database |
| `404` | Photo exists in the database but the source file is no longer on disk |
| `500` | Source file exists but could not be processed into a thumbnail (e.g. corrupt file) |

---

## Database

FrameFlow uses SQLite. The database file location is set by `FRAMEFLOW_DATABASE_PATH`
(default: `data/frameflow.db`).

The database is initialized automatically on startup — schema and migrations are applied before
the first request is served. Manual setup is not required.

**Current schema version:** 6

**Tables:**

| Table | Purpose |
|---|---|
| `photos` | One row per known photo, identified by its content hash. `available=1` means the file was present in the last sync. `source_path` is empty (`NULL`) for a detached photo: one whose path now holds different content, kept for its display history (ADR-0012). |
| `photo_history` | One row per display event, keyed by photo id and client name. |
| `schema_version` | Single-row version tracker for migration management. |

### Backups

Back up the database file while FrameFlow is stopped, or use SQLite's online backup API
(`sqlite3 frameflow.db ".backup backup.db"`). The database is the only stateful artifact —
original photo files live in the library directory you control.

### Migrations and rollback

Migrations run automatically at startup and are forward-only. Before the first migration step
runs, FrameFlow copies the database to `<database>.v<old version>.bak` next to it (for a v5
database, `data/frameflow.db.v5.bak`) and logs
`Backed up schema v5 database before migrating: <path>`. An existing backup file is never
overwritten, and no backup is written when no migration runs. Delete the backup yourself once
you no longer need to roll back.

A rollback must restore the backup **and** the previous image together. Do not run only one
of them:

- The previous image does not undo a migration. Started against a v6 database, a v5 image
  re-stamps it as schema v5 but keeps the rebuilt `photos` table. Detached photos (empty
  `source_path`) then come back from the v5 code with the path `None`: their thumbnails fail
  (`404 Photo file not found`), and sync treats `None` as a missing library path.
- The backup alone, under the new image, is simply migrated again at the next start.

To roll back after an upgrade:

1. Stop FrameFlow (`docker compose down`, or stop the process).
2. Replace the database with the backup, keeping the upgraded file in case you need it:

   ```bash
   mv data/frameflow.db data/frameflow.db.v6
   cp data/frameflow.db.v5.bak data/frameflow.db
   ```

3. Start the previous image or release.

Display events recorded after the upgrade are lost by the rollback; photos are rediscovered by
the next sync.

---

## Logging

Logs are written to **stdout** in key=value format:

```
timestamp=2026-06-29 12:00:00,000 level=INFO logger=frameflow.workers.sync message=Scheduled sync loop started (interval=300s)
```

Set `FRAMEFLOW_LOG_LEVEL=DEBUG` to see per-file sync activity.

### Key log events

| Logger | Level | Event |
|---|---|---|
| `frameflow.workers.sync` | `INFO` | Sync loop started, sync loop stopped, scheduled sync completed (with photo count) |
| `frameflow.workers.sync` | `DEBUG` | Scheduled sync skipped (another already running) |
| `frameflow.workers.sync` | `ERROR` | Scheduled sync failed (with traceback) |
| `frameflow.scanning.synchronizer` | `WARNING` | File skipped during sync due to read error (with traceback) |
