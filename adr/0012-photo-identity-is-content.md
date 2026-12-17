# ADR-0012: Photo Identity Is Content; a Path Is Where a Photo Currently Lives

- Status: Accepted (issues #116, #117). Identity, rule 2 wording and the detached rule
  amended by ADR-0013 for reference providers.
- Date: 2026-11-30

## Context

`Photo.id` is the SHA-256 of the file's bytes, stored as `photos.content_hash`.
`photo_history.photo_id` references `photos(content_hash)` with `ON DELETE CASCADE` and no
`ON UPDATE` action. (Schema v11 renamed the column to `photos.photo_key`, issue #146; the
rules below are unchanged.) `photos.source_path` is `NOT NULL UNIQUE`.

Before this decision, when sync found new content at a stored path, it rewrote that row's
`content_hash` in place (`INSERT … ON CONFLICT(source_path) DO UPDATE`). That breaks in two
ways:

- **#116.** If the old content has display history, the foreign key rejects the rewrite. The
  file is skipped as `PhotoConflictError` on every sync. This happens when a photo is edited
  in place, and when a deleted photo's name (`IMG_0001.jpg`) is reused by a different photo.
  For an edit, the display endpoint also keeps serving the old display JPEG, which is keyed
  by the old ID.
- **#117.** A photo cannot move onto a path that another row still holds, whether that row is
  available (two files swapped names, or a rename cycle) or a stale unavailable row.

Options considered (Phase 1 review of #116):

- **A. Detachable path:** keep the content hash as identity and let a row lose its path.
- **B. Key history on the surrogate `photos.id`:** this lets a row's hash change. But a reused
  name would inherit a stranger's history, and it contradicts the rule that `photos.id` is
  internal only.
- **C. Heuristic carry-over without a schema change:** an available row means an edit, so its
  history moves to the new hash. An unavailable row means a reused name. This misclassifies a
  delete and re-create that happen between two syncs, and it leaves #117 unsolved.

## Decision

A stored photo is identified by its content hash for its whole life, and its content hash is
never rewritten. `source_path` is a nullable, unique attribute that sync assigns to whichever
photo's content is at that path. A photo whose path is taken by different content keeps its ID
and display history with no path until its content reappears.

This applies to the `local` provider. Reference providers use provider-scoped identity
(ADR-0013).

### Sync rules (`PhotoRepository.upsert`, one transaction per file)

1. **Free the path.** If a row holding different content has this path:
   - if that row has display history, detach it (`source_path = NULL`, `available = 0`);
   - otherwise delete it, because it has nothing to keep.
2. **Reattach by hash.** If a row already holds this content, move it to this path and mark
   it available. This covers renames and moves (#114), reverting an edit, and swaps and
   cycles (#117).
3. **Otherwise insert a new row.** A plain `INSERT`, with no `ON CONFLICT` rewrite.

Consequences of the rules:

- An edited photo is a new photo with no history. Under least-recently-displayed rotation it
  is shown next. This is accepted.
- A reused file name starts with a clean history.
- Local rows with a `NULL` path (detached rows) are never returned by `list_all`, `list_paths` or `get_by_id`, and
  `delete_missing` never removes them. For local rows, `source_path` is required. Reference rows
  have no path (ADR-0013).

### Display JPEG cache

The cache stays keyed by `Photo.id`. New content gets a new ID, so it gets a new display JPEG
automatically. Old JPEGs are orphaned but harmless; cleaning them up is deferred.

### Schema v6 and migration

- `photos.source_path` becomes nullable (still `UNIQUE`; SQLite allows many `NULL`s).
- SQLite cannot drop `NOT NULL` in place, so `storage/migrations.py` rebuilds `photos`:
  1. With `PRAGMA foreign_keys = OFF` set outside any transaction, one transaction creates the
     new table, copies every row with its `id`, drops the old table and renames the new one.
  2. It then recreates the indexes, restores `sqlite_sequence`, and requires
     `PRAGMA foreign_key_check` to return no rows. If any rows come back, it rolls back.
  3. Foreign keys are switched back on afterwards. `photo_history` is not touched.
- Each migration step stamps its own version, so older databases migrate in a chain
  (4 → 5 → 6, 5 → 6).
- The Alembic baseline remains tracked separately (#107). This step exists only in
  `storage/migrations.py`.

### Backup and rollback

- **Forward-only.** No down-migration is provided.
- **Backup.** Before the first migration step runs, FrameFlow writes a consistent copy of the
  database to `<database>.v<old version>.bak` (for today's databases, `frameflow.db.v5.bak`)
  and logs its path. An existing backup file is never overwritten. Nothing is written when no
  migration runs.
- **Rollback.** Stop FrameFlow, restore the backup over the database file, and run the
  previous image (`docs/operations.md`, "Backups").

## Consequences

- #116 and #117 are fixed by the same rule, and `PhotoConflictError` becomes a defensive path
  rather than an expected outcome.
- The invariant "a row's hash never changes" makes thumbnail `Cache-Control: immutable` and
  the display JPEG cache key correct by construction.
- Detached rows accumulate, one per edited or replaced photo that had been displayed. They
  are small, and they hold the history that a revert restores.
- Orphaned display JPEGs accumulate until a cleanup job exists.
- Rolling back to a v5 image needs the backup file. v5 code does not know about detached
  rows and would re-stamp a v6 database as version 5, so do not run it against a v6 database.
