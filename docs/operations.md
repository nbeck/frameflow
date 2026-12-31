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
| `FRAMEFLOW_REFERENCE_SYNC_ENABLED` | `false` | Start the reference sync worker (needs `FRAMEFLOW_LINK_KEY` and a reference library). See [Reference sync worker](#reference-sync-worker). |
| `FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS` | `3600` | Seconds between polls of each reference library, jittered by ±20%. Minimum 900. |
| `FRAMEFLOW_DISPLAY_REPEAT_SECONDS` | `10` | Seconds a display gets the same photo again when it asks twice (DAKboard asks twice per refresh). The repeat records no history and makes no provider request. Kept in memory only. `0` turns it off. |
| `FRAMEFLOW_ACCESS_TEAM_DOMAIN` | unset | Cloudflare Access team domain for the admin page, `https://<team>.cloudflareaccess.com`. Must be HTTPS. |
| `FRAMEFLOW_ACCESS_AUD` | unset | AUD tag of the Access application that protects `/admin`. |
| `FRAMEFLOW_ADMIN_EMAILS` | unset | Comma-separated emails allowed on `/admin`. The admin page is on only when all three admin settings are set and valid; otherwise `/admin` returns `404` and startup logs one INFO (missing) or WARNING (malformed) line naming the setting, never its value (ADR-0015). |
| `TZ` | `UTC` | IANA time zone (e.g. `America/Chicago`) used for times on the admin page. Times always show the zone abbreviation. An invalid name falls back to UTC with a warning. |
| `FRAMEFLOW_REFERENCE_CACHE_MAX_MB` | `1024` | Megabytes of cached display JPEGs kept per reference library. After each new file is stored, the least recently served files are deleted until the library is under the cap; they are fetched again when needed. Local libraries are never trimmed. Must be greater than 0. |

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

Reference libraries (ADR-0013) are synchronized from their provider, not from disk, by the
[reference sync worker](#reference-sync-worker). Each poll applies one listing to one
library, under these rules:

- A listing that would remove more than half of the library's available photos is **held**:
  nothing is applied, the provider position is not advanced, the library shows
  `degraded` / `anomaly` in `frameflow admin library list`, and one warning is logged. The
  check is repeated on every poll, so a held listing clears itself if the album recovers.
- If the removals are intended (the album owner really deleted most photos), accept them
  once with **Accept held sync** on the library's admin page, or
  `docker compose exec frameflow frameflow admin library accept-sync <slug>`. The
  next poll applies the listing, and later polls are guarded again.
- A provider throttle sets the library to `throttled` with the time it may retry. A revoked
  link sets `degraded` / `link_revoked`; replace it with **Replace link** on the admin page or `frameflow admin library set-link`.
- After each applied poll, display cache files of changed or removed photos are deleted.

### Reference sync worker

A background thread polls each reference library. It ships **off**
(`FRAMEFLOW_REFERENCE_SYNC_ENABLED=false`), and it starts only when all three hold: the flag
is `true`, `FRAMEFLOW_LINK_KEY` is set, and at least one reference library exists. Startup
logs one line either way:

```
Reference sync worker started (libraries=1, interval=3600s)
Reference sync worker not started: FRAMEFLOW_REFERENCE_SYNC_ENABLED is false
Reference sync worker not started: FRAMEFLOW_LINK_KEY is not set
Reference sync worker not started: no reference libraries
```

The libraries are read at startup: a worker that did not start because no reference library
existed starts at the next restart after one is added. Once running, it picks up added and
removed libraries within a minute.

**Turn it on.** Add `FRAMEFLOW_REFERENCE_SYNC_ENABLED=true` to the env file and recreate the
container (`docker compose up -d --force-recreate`), then check the startup line in
`docker compose logs frameflow`.

**What it calls.** For each library, once per interval: the provider's shared-album
listing. For a `ck` library that is Apple's CloudKit web service at
`ckdatabasews.icloud.com` and the partition host it names. For an `ss` (legacy album)
library it is one `pNN-sharedstreams.icloud.com` host, worked out from the link and updated
if Apple moves the album. It never downloads photos; display images are fetched on demand.
The link is decrypted for that poll only and is never logged.

**How it schedules.**

- Each library is polled every `FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS` (default 3600,
  minimum 900), jittered by ±20%.
- First polls start 60 seconds after startup and are staggered across the first interval
  (at most 10 minutes).
- Every 24 hours a library gets a full re-list instead of a change listing.
- A throttled response pauses **every** library until the provider's retry time (at least
  60 seconds). The pause is in memory and is lost on restart.
- One library failing (provider error, undecryptable link, locked database) is logged and
  retried at its next poll; the other libraries and the local sync loop carry on.
- The worker uses its own database connection, with the same 5-second busy timeout as the
  server.

**Turn it off.** Set `FRAMEFLOW_REFERENCE_SYNC_ENABLED=false` (or remove the line) and
recreate the container. Stored photos stay, and displays keep showing them; nothing is
polled until it is turned on again.

Poll results show in the `libraries` section of [`GET /status`](#get-status-example-response).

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
| `GET` | `/health` | Returns `{"status": "ok"}` when the database can take a write, else `503` with `{"status": "unavailable"}`. Also `503` when every write on the server's own connection has failed for at least 60 seconds, the latest within 300 seconds; one successful write clears it. The result is cached for 5 seconds; the reason is only in the log (`Health: the database cannot save changes`). |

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
  "sync_running": false,
  "display_failures": [],
  "libraries": [
    {
      "id": "default",
      "provider": "local",
      "status": "ok",
      "status_detail": null,
      "last_synced_at": null,
      "photo_count": 312,
      "last_outcome": null,
      "skipped_videos": 0,
      "skipped_live_video_parts": 0
    },
    {
      "id": "smiths",
      "provider": "ck",
      "status": "ok",
      "status_detail": null,
      "last_synced_at": "2026-12-06T18:00:00+00:00",
      "photo_count": 48,
      "last_outcome": "applied",
      "skipped_videos": 2,
      "skipped_live_video_parts": 0
    }
  ]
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

`libraries` lists every library, local and reference. `photo_count` counts the photos a
display can show, `status` / `status_detail` and `last_synced_at` come from the database, and
`last_outcome` (`applied`, `held_anomaly`, `throttled`, `link_revoked`, `link_changed`,
`link_key`, `failed`), `skipped_videos` and `skipped_live_video_parts` are the reference sync
worker's last poll since startup (`null` / `0` before it, and always for the local library).
The section never holds a link, token, provider state or provider asset ID.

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

**Current schema version:** 11

**Tables:**

| Table | Purpose |
|---|---|
| `photos` | One row per known photo, identified by `photo_key`: the file's content hash for a local photo, the provider-scoped ID for a reference photo (ADR-0013; named `content_hash` before v11). `available=1` means the file was present in the last sync. `source_path` is empty (`NULL`) for a detached photo: one whose path now holds different content, kept for its display history (ADR-0012). |
| `photo_history` | One row per display event, keyed by photo id and client name. |
| `schema_version` | Single-row version tracker for migration management. |

### Backups

Back up the database file while FrameFlow is stopped, or use SQLite's online backup API
(`sqlite3 frameflow.db ".backup backup.db"`). The database is the only stateful artifact —
original photo files live in the library directory you control.

The database runs in SQLite's WAL mode (ADR-0016), so while FrameFlow runs, recent changes are
in `frameflow.db-wal` next to `frameflow.db`:

- **Never copy `frameflow.db` alone while FrameFlow runs.** Use the backup API, which
  includes those changes.
- A clean stop folds them into `frameflow.db` and removes `-wal` and `-shm`. If they are still
  there after a stop (a crash, or a scan that was still running), keep them with
  `frameflow.db`: they hold saved data.
- Do not open the file from the Mac while a container has it open (the development
  `docker-compose.yml` bind-mounts `./data`). WAL needs memory shared by every process that
  uses the file, and a container does not share it with the host. Run `sqlite3` or Python
  inside the container instead.

### Migrations and rollback

Migrations run automatically at startup and are forward-only. Before the first migration step
runs, FrameFlow copies the database to `<database>.v<old version>.bak` next to it (for a v10
database, `data/frameflow.db.v10.bak`) and logs
`Backed up schema v10 database before migrating: <path>`, then
`Migrated database schema to v11` for each step. An existing backup file is never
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
   for s in "" -wal -shm -journal; do
     [ ! -e "data/frameflow.db$s" ] || mv "data/frameflow.db$s" "data/frameflow.db.v11$s"
   done
   cp data/frameflow.db.v10.bak data/frameflow.db
   ```

   The loop moves the `-wal`, `-shm` and `-journal` files too. One left behind belongs to the
   old database, and SQLite could apply it to the restored one and corrupt it.

3. Start the previous image or release.

Display events recorded after the upgrade are lost by the rollback; photos are rediscovered by
the next sync.

### Overview warnings

The admin page's Overview lists these under **Needs attention**:

| Warning | Meaning | What to do |
|---|---|---|
| `Database can't save changes.` | The checks behind [`/health`](#health) are failing: the database refuses a write, or every write on the server's own connection has failed for at least 60 seconds. `/health` returns `503` at the same time, so an uptime monitor that watches it sends its email. | Restart FrameFlow (`docker compose restart frameflow`), then check that `/health` returns `200`. If it does not, look for `Health: the database cannot save changes` in the log: it names the reason (a full disk, for example). |
| `Status unavailable: database busy` | The page could not read the database within a second, so it leaves out the library and display tables. The log line `admin overview: the database could not be read` names the reason. | Reload the page. If it stays, restart FrameFlow. |
| `Display <id>: no photo served in 1 hour` | The display got a photo in the last 24 hours but none in the last hour, and yesterday it got one in the 30 minutes before this time of day. Nothing is emailed: `/health` does not cover it. | Check that the screen is on and online, then look for that display's requests in the log. If several displays stopped together, or `/health` is `503`, restart FrameFlow. |

The display warning compares with yesterday so that idle screens and screens that sleep at night
do not warn. Three limits:

- "Time of day" follows `TZ`.
- A screen that stops while it is asleep is flagged only after its usual wake time. The warning
  can also appear for a day after a screen's schedule changes. It clears at the next photo.
- Displays in `FRAMEFLOW_DISPLAY_TOKENS` are never checked.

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
| `frameflow.api` | `INFO` | Reference sync worker started, or not started with the reason |
| `frameflow.workers.reference_sync` | `INFO` | Reference sync `<library>`: applied (with counts); worker stopped |
| `frameflow.workers.reference_sync` | `WARNING` | Library poll failed (error type, no token or URL); link cannot be decrypted; every library paused (throttled) |
| `frameflow.workers.reference_sync` | `ERROR` | Worker could not open the database; a worker step failed (retried a minute later) |
| `frameflow.services.health` | `WARNING` | The database cannot save changes (with the reason); `INFO` when it can again |
| `frameflow.api.admin` | `WARNING` | The Overview could not read the database (SQLite error name) |
| `frameflow.scanning.synchronizer` | `WARNING` | File skipped during sync due to read error (with traceback) |
