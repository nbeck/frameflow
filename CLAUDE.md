# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

This project uses `uv` for package management and `just` as the task runner. The `justfile` is the canonical source for commands.

```bash
just setup      # install dependencies and set up pre-commit hooks
just test       # run pytest with coverage
just lint       # ruff + black check + mypy
just format     # auto-fix ruff and black
just check      # lint + test (full CI-equivalent)
just docs       # serve MkDocs locally
just docs-build # build strict MkDocs static site
just clean      # remove build artifacts and caches
```

Run a single test file:
```bash
uv run pytest tests/unit/test_photo_service.py
```

Run a single test by name:
```bash
uv run pytest -k "test_next_photo"
```

Run only unit or integration tests:
```bash
uv run pytest -m unit
uv run pytest -m integration
```

Start the API server (preferred — reads FRAMEFLOW_HOST and FRAMEFLOW_PORT from settings):
```bash
uv run frameflow
```

Lower-level alternative (bypasses FRAMEFLOW_HOST and FRAMEFLOW_PORT):
```bash
uv run uvicorn frameflow.api.app:app --host 127.0.0.1 --port 8000
```

For development with auto-reload:
```bash
uv run uvicorn frameflow.api.app:app --reload
```

## Architecture

FrameFlow is a self-hosted photo delivery platform. It syncs photos from providers (local filesystem today, cloud adapters later), stores them in a SQLite database, and serves them via a REST API to display clients like DAKboard.

### Layer map

| Package | Responsibility |
|---|---|
| `api/` | FastAPI app, route handlers, dependency wiring |
| `domain/` | Core dataclasses (`Photo`, `Album`, `Library`, `Client`, `DisplayEvent`) |
| `providers/` | `FileProvider` protocol + `LocalFileProvider` adapter; `FileCandidate` model. `ReferenceProvider` protocol + `CloudKitProvider` (`ck`) and `SharedStreamsProvider` (`ss`, legacy shared albums), picked per library by `reference_provider_factory` in `services/reference_fetch.py` |
| `scanning/` | `PhotoScanner` (orchestrates discovery) + `PhotoSynchronizer` (reconciles candidates into DB) |
| `metadata/` | `MetadataExtractor` — reads EXIF/image info from `FileCandidate` |
| `derivatives/` | `DisplayImageCache` (display JPEGs under `FRAMEFLOW_GENERATED_PATH`) + `DisplayFailures` (undecodable photos, shown in /status) |
| `storage/` | `PhotoRepository` (SQLite CRUD), `schema.py` (raw SQL DDL), `migrations.py` (version tracking) |
| `history/` | `RotationHistoryRepository` — records `DisplayEvent` rows |
| `rotation/` | `RotationEngine` + `LeastRecentlyDisplayedPolicy` — picks next photo |
| `services/` | `PhotoService` (orchestrates get_next/list), `PhotoSelectionService` (bridges engine to service) |
| `config/` | `Settings` (pydantic-settings, `FRAMEFLOW_` env prefix), loaded via `load_settings()` |
| `infrastructure/` | Structured logging setup |
| `workers/` | Background job stubs (scanning scheduler lives in `scanning/scheduler.py`) |
| `clients/dakboard/` | DAKboard display client adapter (extensible pattern for future clients) |

### Request flow for `/photos/next`

```
GET /photos/next?client_id=X
  → require_admin_token (router dependency; 401 before any route logic, ADR-0011)
  → photos route
  → PhotoService.get_next_photo(client_id)
    → PhotoRepository.list_all()
    → RotationHistoryRepository.last_displayed_for_client(client_id)  ← latest display per photo, whole history
    → PhotoSelectionService.next_photo(photos, history)
      → RotationEngine → LeastRecentlyDisplayedPolicy
    (missing source files are marked unavailable and skipped; selection reruns)
    → RotationHistoryRepository.record(DisplayEvent)
  → FileResponse (serves file directly from source_path)
```

`GET /displays/{display_id}/photo` uses the same loop through `PhotoService.get_next_display_image`, and inside `_rotation_lock` also calls `DisplayImageCache.get_or_create` before recording history (undecodable photos go to `DisplayFailures` and are skipped). It serves the cached JPEG, not the original. It requires that display's token (`require_display_token`), and every route except `/health` requires a token (ADR-0011).

Reads are library-scoped: `list_all(library_id)` and `last_displayed_for_client(library_id, …)` only see one library. The display route gets its library from `get_display_library_id` (`DEFAULT_LIBRARY_ID` until RM4); admin routes pass `DEFAULT_LIBRARY_ID`.

### Sync flow

```
PhotoScanner.scan()
  → FileProvider.discover() → Iterable[FileCandidate]
  → PhotoSynchronizer.sync(candidates)
    → MetadataExtractor.extract(candidate) → Photo
    → PhotoRepository.upsert(photo)
    → PhotoRepository.delete_missing(current_paths)  ← reconciliation step
```

Reference libraries are polled by `ReferenceSyncWorker` (`workers/reference_sync.py`, off unless `FRAMEFLOW_REFERENCE_SYNC_ENABLED`): its own thread and SQLite connection, decrypts each link per poll, and calls `ReferenceSynchronizer.sync`.

### Dependency injection

`api/dependencies.py` wires everything together using FastAPI `Depends`. The database connection is a module-level `lru_cache` singleton (`sqlite3.Connection`). New dependencies should follow the same pattern.

### Configuration

All settings use the `FRAMEFLOW_` env prefix and load from `.env`. Copy `.env.example` to `.env` to get started. Key settings: `FRAMEFLOW_DATABASE_PATH`, `FRAMEFLOW_PHOTO_LIBRARY`, `FRAMEFLOW_LOG_LEVEL`.

### Database

SQLite is the current database. The schema is defined as raw SQL in `storage/schema.py` (`SCHEMA_SQL` + `SCHEMA_VERSION`). The file runs in WAL mode, and every write goes through `write_transaction` in `storage/transactions.py`, which rolls back on any failure; writes on the server's shared connection also hold `write_lock` (ADR-0016). Alembic is present for future PostgreSQL migration readiness — avoid PostgreSQL-specific SQL until that transition is explicit. Every schema change requires bumping `SCHEMA_VERSION` and adding a step to `_STEPS` in `storage/migrations.py`, with a test that a fresh database matches a migrated one. Alembic revisions start once the baseline from #129 exists.

### Originals are immutable

Original photo files are never modified. Generated derivatives (thumbnails, etc.) go to a separate path and can be regenerated. This is a hard rule (ADR-0004).

### Providers

New providers implement the `FileProvider` protocol (`providers/protocols.py`). Provider-specific logic must not leak into API handlers or services.

### ADRs

Architectural decisions are recorded in `adr/`. Write an ADR before implementing irreversible or high-impact changes.

## Development Workflow

### Core Principles

- Keep the architecture intentionally simple.
- Prefer the smallest production-quality implementation.
- Avoid unnecessary abstractions, frameworks, or refactors.
- Limit changes to the scope of the current GitHub issue.
- Follow existing project patterns whenever possible.

### Established Architectural Decisions

Treat these as settled unless explicitly told otherwise:

- `Photo.id` is the canonical domain identifier. For the current filesystem implementation, `Photo.id` is the file's content hash (stored in `photos.photo_key`, named `content_hash` before schema v11) for the photo's whole life (ADR-0012). This applies to the `local` provider. Reference providers use provider-scoped identity (ADR-0013).
- A stored row's `photo_key` is never rewritten. New content at a stored path is a new photo; the old row is detached (`source_path = NULL`, `available = 0`) if it has display history, and deleted otherwise (ADR-0012).
- SQLite `photos.id` is an internal surrogate key only.
- `source_path` is a nullable, unique attribute: where a photo currently lives. Sync first frees the path from any row holding different content, then moves the row that holds this content onto the path, else inserts (ADR-0012). Repository reads (`list_all`, `list_paths`, `get_by_id`, `delete_missing`) ignore detached rows. For local rows, `source_path` is required. Reference rows have no path (ADR-0013).
- Schema migrations are chained steps in `storage/migrations.py` (`_STEPS`), each stamping its own version. Before the first step runs, the database is backed up to `<db>.v<old version>.bak` (never overwritten). Migrations are forward-only; rollback = restore that backup and the previous image together.
- API routes remain thin.
- `PhotoService` owns orchestration.
- Repository classes own persistence.
- Domain models live under `frameflow.domain`.
- Dependency wiring remains in `frameflow.api.dependencies`.

Do not re-investigate or redesign these decisions unless specifically requested.

### Phase 1 — Investigation

Before editing any files:

1. Read the GitHub issue.
2. Inspect all relevant source files.
3. Inspect related tests.
4. Produce a concise implementation plan including: files to modify, summary of proposed changes, architectural considerations, and anything intentionally left out of scope.

**Do not edit any files until the plan is approved.**

### Phase 2 — Implementation

After approval:

- Implement the smallest production-quality solution.
- Reuse existing project patterns.
- Avoid unrelated cleanup.
- Keep commits focused on the issue.
- Add or update tests where appropriate.

### Phase 3 — Validation

Run and iterate until all pass:

```bash
uv run ruff check .
uv run black --check .
uv run mypy .
uv run pytest
```

Fix failures automatically — do not ask the user to fix formatting or test failures manually.

### Phase 4 — Review Package

When implementation is complete, do not commit immediately. Provide:

- **Summary** — brief description of what changed
- **Files changed** — list every modified file
- **Tests added or updated** — summarize all test additions and changes
- **Validation** — Ruff, Black, MyPy, Pytest results
- **Git diff** — complete `git diff` output

**Wait for approval before committing.**

### Phase 5 — Commit

After approval:

- Stage only the intended files.
- Create the requested commit.
- Push the branch.
- Create the GitHub Pull Request.
- Wait for GitHub Actions to complete and report CI results.

**Do not merge the PR. Do not delete branches. Wait for approval before merging.**

### Architecture Review Gate

If an issue involves any of the following, perform an architecture review first and wait for approval before implementation:

- Domain models
- Repositories or persistence
- Synchronization
- API contracts
- Database schema
- Photo identity

## Testing

- **Markers**: `unit`, `integration`, `contract` — tag every test with one.
- **Coverage threshold**: 80% (enforced by `pytest --cov`).
- **Async**: `pytest-asyncio` is configured with `asyncio_mode = "auto"`.
- **Test data**: use synthetic images only; never commit personal photos.
- Provider contract tests must cover: empty library, new asset, metadata update, asset removed, duplicate content, download failure, retry, provider unavailable.
