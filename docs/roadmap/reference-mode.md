# Reference Mode: Build Plan

## Status

**Ready to build.** This plan builds what ADR-0013 (provider-scoped photo identity) and
ADR-0014 (multi-library hosting for family and friends) decide. Both ADRs were accepted on
2026-12-05. No issues are filed yet.

## Decisions (Nate, 2026-12-05)

| Question | Decision | Recorded in |
|---|---|---|
| Revoke purge bound | Within 2 hours of the link going off. | ADR-0014, "Display cache cap and purge"; RM7 |
| Cache cap | 1 GB per library (the Mac mini has about 357 GiB free). | ADR-0014, "Display cache cap and purge"; RM6 |
| Anomaly guard | A listing that replaces more than 50% of a library is held until `accept-sync`. | ADR-0013, "Consequences"; RM5 |
| Display tokens | Reference displays use a hashed `displays` table (amends ADR-0011). | ADR-0014, "Impact on ADR-0011"; ADR-0011; RM4 |
| Edit spike | Skipped. The fingerprint stays Inferred. The first real edit is checked after RM5 and recorded in ADR-0013. | ADR-0013, rule 3; RM5 |
| `cryptography` dependency | Approved. | ADR-0014, "Link tokens are credentials"; RM4 |
| Kill switch | Keeps library rows and encrypted links, purges reference caches. Reversible. | ADR-0014, "Accepted risk"; RM7 |

## Objective

One FrameFlow instance, hosted by Nate, shows photos from other families' iCloud Shared
Albums (OS 27 share links) on their displays, without storing originals:

- The server keeps IDs and metadata, plus a capped cache of 1920 px display JPEGs with all
  EXIF and GPS removed.
- A family's cache is purged when its link is revoked or the family is removed.
- Beck Family stays on the local folder. Its identity, history and behavior do not change.

## How to use this plan

- Each milestone is one Claude Code pull request, in order. Each one can ship on its own and
  leaves the instance working.
- The CLAUDE.md workflow applies to each: investigation, plan, approval, implementation,
  validation, review package. Milestones RM1, RM2 and RM5 touch schema, persistence,
  synchronization or identity, so each needs the architecture review gate first.
- Pull requests use `Refs #N`, not closing keywords. Nate closes each issue after the
  post-merge check.
- No milestone calls Apple in CI. Provider tests use recorded, redacted fixtures.
- Sizes: **S** is under about 300 changed lines including tests. **M** is about 300–700.
  **L** is about 700–1,000. Anything bigger is split before it starts.

## Milestones at a glance

| # | Milestone | Size | Ships | Depends on |
|---|---|---|---|---|
| RM1 | Schema v7 and the library model | M | Tables and columns; no behavior change | ADRs accepted |
| RM2 | Library-scoped reads and per-library cache paths | M | Local photos served from `default/` | RM1 |
| RM3 | CloudKit share-link provider (offline) | L | Adapter and contract tests, unused at runtime | RM1 |
| RM4 | Operator CLI, link encryption, database display tokens | M | Nate can add a family and a display | RM1, RM2 |
| RM5 | Reference sync worker, split into RM5a–RM5c (see RM5) | — | Reference libraries fill with metadata rows | RM3, RM4 |
| RM5a | Reference sync storage | M | Schema v8; no behavior change | RM4 |
| RM5b | Reference synchronizer and `accept-sync` | M | Synchronizer and CLI, unused at runtime | RM3, RM5a |
| RM5c | Reference sync worker | L | Reference libraries fill with metadata rows | RM5b |
| RM6 | Cache-backed serving path | L | A family's display shows their photos | RM2, RM5 |
| RM7 | Hardening: budgets, revoke purge, degraded mode | M | Polite, bounded and self-cleaning in production | RM6 |
| RM8 | Follow-up: rename `content_hash` to `photo_key` (see "Known tech debt") | M | Schema v11; no behavior change | RM7 |
| SSa | Legacy albums: manual check script, ADR-0013 draft section | M | A script only Nate runs; no behavior change | RM7 |
| SSb | Legacy albums: `SharedStreamsProvider` (offline) | L | Adapter and unit tests, unused at runtime | SSa and its check results |
| SSc | Legacy albums: contract suite over `ck` and `ss` | M | Tests only | SSb |
| SSd | Legacy albums: link parsing, provider dispatch, docs | M | A family can be added with a legacy album link | SSc |

## RM1: Schema v7 and the library model

**Scope**

- `SCHEMA_VERSION = 7`, with one new step in `_STEPS`. The existing backup runs first, as
  for every step.
- New `libraries` table, as specified in ADR-0014. The step inserts a row for
  `default` (`provider = 'local'`).
- New `displays` table: `display_id` (primary key), `library_id` (references
  `libraries.id`), `token_sha256`, `created_at`, `updated_at`. It stays empty until RM4.
- New `apple_pause` row or key-value table for the global `retryAfter` pause that survives a
  restart. It is unused until RM7.
- `photos` gains `provider_asset_id TEXT NULL` and a unique index on
  `(library_id, provider_asset_id)` where `provider_asset_id IS NOT NULL`.
- `photos.library_id` already exists and is always `"default"`, so no backfill is needed.
- `photos.library_id` and `photo_history` keep their current constraints. Reference rows
  store `Photo.id` in `content_hash` (ADR-0013, "Where `Photo.id` is stored"; renamed
  `photo_key` in schema v11 by RM8).
- Domain: a `Library` dataclass already exists in `domain/models.py`. Extend it or replace
  it to match the table. Add a `LibraryRepository` with `get`, `list`, `add` and `delete`.
- Only SQL that SQLite and PostgreSQL both accept. No PostgreSQL-only syntax.

**Files:** `storage/schema.py`, `storage/migrations.py`, `domain/models.py`, new
`storage/libraries.py`, `tests/unit/test_migrations.py`, new
`tests/unit/test_library_repository.py`.

**Tests**

- The fresh-vs-migrated schema test (`test_fresh_database_matches_migrated_database`)
  covers v7: a v6 database migrated to v7 matches a fresh v7 database, table by table and
  index by index.
- A v6 database with photos and history keeps every photo ID and history row after the
  migration.
- A `<db>.v6.bak` backup is written before the step runs.
- The `default` library row exists after a fresh create and after a migration.
- The unique index rejects two rows with the same `(library_id, provider_asset_id)` and
  allows many rows with `NULL`.
- `LibraryRepository` round-trip, including the slug format check.

**Nate verifies after merge**

- Deploy the new image. The startup log shows the migration from 6 to 7, and
  `<db>.v6.bak` exists next to the database.
- Beck Family displays keep rotating. `/status` matches the photo count from before.

## RM2: Library-scoped reads and per-library cache paths

**Scope**

- Every `PhotoRepository` and `RotationHistoryRepository` read and write used by the
  display path takes a `library_id`. Display routes pass the display's library. Today every
  display maps to `default`.
- Repository reads use the ADR-0013 rule:
  - local rows: `available = 1 AND source_path IS NOT NULL`;
  - reference rows: `available = 1`.
- Domain `Photo` gets a source value: `LocalSource(path)` or `ReferenceSource(provider,
  provider_asset_id)`. `Photo.source_path` becomes a property that only local photos have.
  Callers that need a path check the source kind.
- `DisplayImageCache` paths become
  `display/max{edge}-q85-v1/<library_id>/<shard>/<Photo.id>.jpg`. The shard is the first
  two characters after any provider prefix.
- At startup, existing local cache files move under `default/`. Any that cannot be moved
  are left for regeneration on the next request.
- `/photos/next` and `/photos/{id}/thumbnail` stay local-only. They return 404 for reference
  photos, because they serve originals.

**Files:** `domain/models.py`, `storage/photos.py`, `history/repository.py`,
`services/photo_service.py`, `services/photo_selection.py`, `derivatives/display.py`,
`api/routes/display.py`, `api/routes/photos.py`, `api/dependencies.py`, and the matching
unit and integration tests.

**Tests**

- Two libraries with overlapping photo IDs: a display bound to library A never receives a
  photo, a history row or a cache file from library B.
- The local read rule still hides detached rows. A reference row with `source_path = NULL`
  and `available = 1` is visible.
- The cache path includes the library directory, and the shard skips the `ck-` prefix.
- The startup move relocates an existing cache file. A second start is a no-op.
- `/photos/next` returns 404 for a reference photo.
- Every existing display, rotation and sync test still passes unchanged, apart from cache
  paths.

**Nate verifies after merge**

- Beck Family displays keep rotating, with no extra render delay after the first pass.
- The cache directory now has a `default/` folder, and the old shard folders are gone.

## RM3: CloudKit share-link provider (offline)

**Scope**

- A `ReferenceProvider` protocol in `providers/protocols.py`, next to `FileProvider`:
  - `list_changes(state) -> ReferenceListing`: assets added, changed and removed, plus the
    new provider state.
  - `fetch_rendition(asset) -> bytes`: one JPEG rendition, in memory.
  - Typed errors: `LinkRevoked`, `ProviderUnavailable`, `Throttled(retry_after)`,
    `TokenExpired`, `RenditionGone`.
- `providers/cloudkit.py`, the `ck` adapter, from spike 2's client:
  - resolve, `changes/zone` with a sync token, and `records/lookup`;
  - the anonymous token kept in memory and renewed after about 18 minutes;
  - rendition choice: `resJPEGMed`, else `resJPEGLarge`, else the original;
  - videos and Live Photo video parts are skipped and counted.
  - a Live Photo's still image is kept and shown as a normal photo (ADR-0014, 2026-12-06).
- Redaction: one helper strips the link token, the anonymous token and signed URLs from every
  log line and exception message.
- `Throttled` carries `retryAfter`. Honoring it is RM5 (in memory) and RM7 (persisted).
- No runtime wiring yet. The adapter is called only by tests.
- Fixtures: recorded responses from the spike-2 shapes, with every token, record name,
  checksum and URL replaced by synthetic values. No real album data is committed.

**Files:** `providers/protocols.py`, new `providers/cloudkit.py`, `providers/models.py`, new
`tests/contract/test_reference_provider_*.py`, new `tests/unit/test_cloudkit_provider.py`,
new `tests/fixtures/cloudkit/*.json`.

**Tests**

The CLAUDE.md provider contract list, for the reference provider:

- **Empty library:** a resolved album with no records gives an empty listing and a sync
  token.
- **New asset:** an added `CPLMaster` and `CPLAsset` pair gives one asset with its
  `provider_asset_id`, dimensions and date.
- **Metadata update:** a changed `CPLAsset` (date or orientation) with the same master gives
  the same `provider_asset_id` and new metadata.
- **Asset removed:** a deleted record gives a removal.
- **Duplicate content:** the same master referenced by two assets gives one photo. The
  fixture "same fingerprint in two listings means same photo" (ADR-0013, rule 3) is
  included.
- **Download failure:** `410 Gone` on a rendition leads to one re-lookup and one retry, then
  `RenditionGone`.
- **Retry:** an expired anonymous token (`401 AUTHENTICATION_FAILED`) leads to one
  re-resolve and one retry, then succeeds.
- **Provider unavailable:** a 5xx or network error gives `ProviderUnavailable`. A
  `THROTTLED` response or HTTP 429 gives `Throttled` with `retry_after`. A resolve failure
  for a turned-off link gives `LinkRevoked`.

Plus:

- An incremental listing with a stored sync token sends that token. A rejected sync token
  falls back to one full listing.
- Redaction: no secret string appears in any captured log record or exception text.
- Videos are skipped.

**Nate verifies after merge**

- CI is green. Nothing changes at runtime.
- Optional, by hand: run the adapter's manual check script against the test album, which
  reads the link from stdin. The output shows counts only.

## RM4: Operator CLI, link encryption, database display tokens

**Scope**

- `frameflow admin` subcommands, run inside the container:
  - `library add <slug> --name <name>`: reads the share link from stdin, validates its form,
    encrypts the token and stores it. It refuses when `FRAMEFLOW_MAX_REFERENCE_LIBRARIES`
    is reached.
  - `library list`: shows ID, name, provider, status, last sync and photo count. It never
    shows a link.
  - `library remove <slug>`: deletes the library's photos, history, displays and cache
    directory. It asks for confirmation unless `--yes` is given.
  - `library set-link <slug>`: replaces a link, from stdin.
  - `display add <display_id> --library <slug>`: creates a token, prints it once, and stores
    its SHA-256.
  - `display remove <display_id>`.
- Encryption: AES-256-GCM from `cryptography`, a new dependency (approved 2026-12-05). The key comes from
  `FRAMEFLOW_LINK_KEY`. The library ID is the associated data, and a key-version byte comes
  first.
- Startup fails closed when any reference library exists and the key is missing or invalid.
- `require_display_token` checks the `displays` table after `FRAMEFLOW_DISPLAY_TOKENS`.
  - It uses the same constant-time compare and the same 401.
  - A `display_id` in both sources fails startup.
  - The display's library comes from where its token was found: the table, or `default`
    for environment tokens.
- New settings in `config/models.py`: `link_key` (`SecretStr`),
  `max_reference_libraries` (default 10).
- `.env.example` and `docs/operations/security.md` document the new secret and how to back
  it up.

**Files:** `__main__.py` or a new `cli/` module, new `security/link_crypto.py`,
`storage/libraries.py`, new `storage/displays.py`, `api/dependencies.py`,
`config/models.py`, `config/loader.py`, `pyproject.toml`, `uv.lock`, `.env.example`,
`docs/operations/security.md`, tests.

**Tests**

- Encrypt and decrypt round-trip. A ciphertext moved to another library ID fails. A wrong
  key fails with an error that contains neither key nor token.
- `library add` rejects a link on argv, an invalid slug, a malformed link, and a library
  beyond the cap.
- `library list` output and `/status` never contain the link token. This is checked with a
  synthetic token string.
- `library remove` deletes rows and the cache directory, and leaves other libraries
  untouched.
- `display add` prints the token once, and the database holds only its hash.
- Auth: a table token for library A gets A's photos. An unknown token, a token for another
  `display_id`, and a missing token all return the same 401. A duplicate `display_id`
  across sources fails startup.
- Startup fails closed with no key, and starts with no key when no reference library
  exists.

**Nate verifies after merge**

- Set `FRAMEFLOW_LINK_KEY` in the deploy environment and back it up with the database.
- Add the test album as library `test` and add a display for it. `library list` shows it,
  and `grep` of the logs and the database finds no link token.
- The display's request returns 503 with `Retry-After`, because no photos have synced yet.
  Beck Family is unaffected.
- Before adding any real family, give the album owner
  [the album owner notice](../operations/album-owner-notice.md).

## RM5: Reference sync worker

RM5 is built as three pull requests under issue #143 (Nate, 2026-12-06), because the whole
milestone was over the L band:

- **RM5a, storage.** Schema v8 adds `photos.rendition_checksum` and `photos.change_tag`,
  the change signals compared on each sync. `reference_photo_id()` builds the
  `ck-<sha256>` ID. `PhotoRepository` gains `reference_rows` and `apply_reference_changes`
  (one transaction per listing, guarded on the library's link). `LibraryRepository` gains
  `reference_libraries`, `set_status` and `accept_sync`. Reference rows store the photo's
  date (taken, else added) in `modified_at`. No behavior change; the v7 to v8 step backs up
  to `<db>.v7.bak`.
- **RM5b, synchronizer.** `services/reference_synchronizer.py` with every ADR-0013 rule and
  the anomaly guard, and the `library accept-sync <slug>` CLI. Nothing calls it at runtime.
- **RM5c, worker.** The polling worker, lifespan wiring and `/status` counts. This is the
  first PR that calls Apple from production. If it runs over the L band, the `/status`
  counts move to a small RM5d.

Decisions for the split (Nate, 2026-12-06):

- `FRAMEFLOW_REFERENCE_SYNC_ENABLED`, default `false`. The worker starts only when it is
  `true` and `FRAMEFLOW_LINK_KEY` is set (RM5c).
- The anomaly guard has no minimum library size.
- `Throttled` also marks the library `throttled` with `throttled_until`, so `/status` shows
  it. The pause itself stays in memory until RM7.
- Incremental polls use the stored sync token, and each library gets one full re-list a day,
  which is how removals missed by an incremental poll are found.
- Skipped-photo counts (undecodable or unsupported assets) are kept in memory, not stored.
- `accept-sync` takes effect at the library's next scheduled poll, not at once.

**Scope**

- A scheduler that polls each reference library on its own timer:
  - `FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS`, default 3600, minimum 900;
  - ±20% jitter, and staggered first polls.
- A `ReferenceSynchronizer` that applies ADR-0013's rules:
  - match by `(library_id, provider_asset_id)`;
  - insert new photos with `Photo.id = ck-<sha256(...)>`;
  - update metadata;
  - on removal, set `available = 0` if the photo has history, else delete it; either way
    delete its cache file;
  - on reappearance, set `available = 1` again;
  - when `fileChecksum` or the change tag changes, delete the cache file so it is
    re-rendered.
- Anomaly guard: a listing that removes or replaces more than half of a library's photos is
  not applied. The library is marked `degraded` with reason `anomaly`, and a WARNING is
  logged. The change is applied after the operator runs `library accept-sync <slug>`.
- `Throttled` pauses all Apple calls in memory until `retry_after`. Persisting the pause is
  RM7.
- `LinkRevoked` marks the library `degraded`. The purge is RM7.
- Library status and last sync time go into `libraries`, and counts go into `/status`.

**Files:** `scanning/scheduler.py` or new `workers/reference_sync.py`, new
`services/reference_synchronizer.py`, `storage/photos.py`, `storage/libraries.py`,
`api/routes/system.py`, `api/app.py` (lifespan), tests.

**Tests**

- New, changed, removed with history, removed without history, reappeared, and checksum
  changed, each against a fake `ReferenceProvider`.
- The anomaly guard holds a listing that replaces more than half of the photos, and
  `accept-sync` applies it.
- Jitter stays within ±20%, and first polls are spread out. These use a seeded random
  source.
- `Throttled` stops every library's next poll until the pause ends.
- A sync failure in one library does not affect another library or the local sync.
- The local sync is unchanged: the existing scanner and synchronizer tests pass as they are.

**Nate verifies after merge**

- Within one poll interval, `/status` shows library `test` with its photo count, and
  `last_synced_at` is set.
- Add a photo to the test album. It appears after the next poll. Remove it, and it goes
  away.
- The logs show no tokens or URLs, and the poll count matches the interval.
- **Edit check** (ADR-0013, rule 3). Edit one photo in the FrameFlow Test album (a crop or a
  filter), wait one sync, and record in ADR-0013's "Edit check" table:
  - whether the photo's provider asset ID changed (compare `provider_asset_id` before and
    after, in the database);
  - whether the cached display JPEG was re-rendered (the sync deletes the old cache file
    when the checksum or change tag changes, and the next serve writes a new one);
  - whether the photo's display history was kept.

  Reference photos are first served in RM6. If RM6 has not merged yet, record the ID result
  now and finish the other two rows after RM6 merges (see RM6).

## RM6: Cache-backed serving path

**Scope**

- `PhotoService._serve_next` is split as ADR-0014 describes:
  - under `_rotation_lock`: select and check the cache;
  - on a miss, outside the lock: fetch the rendition, render it and write it atomically,
    with a 10-second timeout;
  - then re-take the lock to record history.
- Local photos follow the same steps. Their render is local and quick.
- `DisplayImageCache` renders from bytes as well as from a path. The output is the same:
  1920 px, quality 85, EXIF, GPS and XMP removed.
- On a miss failure or timeout, the photo goes into the in-memory failure set and
  selection retries, from cached photos only.
- Prefetch: after serving, a background task renders the display's likely next pick.
- Degraded mode: when Apple is unavailable or paused, selection chooses from cached photos.
  An empty cache returns 503 with `Retry-After: 300`.
- Per-library cache cap: `FRAMEFLOW_REFERENCE_CACHE_MAX_MB`, default 1024. The least
  recently served files are evicted after each write.
- No 302 redirects anywhere.

**Files:** `services/photo_service.py`, `derivatives/display.py`, `derivatives/failures`
(if split), `api/routes/display.py`, `config/models.py`, tests.

**Tests**

- A cache hit makes zero provider calls.
- A miss fetches once, renders, stores, and serves. The stored JPEG has no EXIF and no GPS,
  even though the fixture rendition contains GPS.
- The lock is not held during the fetch: a second display gets a cache hit while the first
  waits on a slow fake provider.
- Two concurrent misses for the same photo leave one valid file.
- A fetch timeout leads to the failure set and a cached photo instead.
- Prefetch warms the next pick and respects a pause.
- The cache cap evicts the least recently served files first, only within the same library.
- Local serving behavior and the display endpoint tests are unchanged.

**Nate verifies after merge**

- The test library's display shows its photos. The first pass of each photo is slower and
  later ones are quick. Check the request timings in the logs.
- `exiftool` on a downloaded display JPEG shows no GPS or EXIF.
- With the network to Apple blocked, or a forced pause, the display keeps rotating cached
  photos.
- Beck Family displays are unaffected.
- If RM5's edit check could not answer the re-render and history rows, repeat the edit now
  and complete ADR-0013's "Edit check" table.

## RM7: Hardening: budgets, revoke purge, degraded mode

**Scope**

- Request budgets over a sliding hour, counting every Apple request:
  - per library: `FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR`, default 120;
  - global: `FRAMEFLOW_APPLE_BUDGET_PER_HOUR`, default 600.
  - When a budget is used up, the library, or every library, is served from cache only.
- A global `retryAfter` pause stored in the database and reloaded at startup.
- Revoke purge: `LinkRevoked` on two polls in a row marks the library `revoked` and deletes
  its photos, history and cache directory, within the 2-hour bound. A WARNING log names the
  library ID only.
- Kill switch: `FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0` stops all reference polling and purges
  every reference library's cache at startup. Rows stay, so the switch can be undone without
  re-entering links.
- `frameflow admin key rotate`: re-encrypts every link token under a new key version.
- `/status`: per-library status, reason, budget use, the pause end time, cache size and
  count.
- `docs/operations/` gets a runbook section: add a family, remove a family, Apple
  throttling, revoked links, rotating the key, and turning reference mode off.

**Files:** new `providers/budget.py` (or in the reference worker), `providers/cloudkit.py`,
`workers/reference_sync.py`, `services/photo_service.py`, `storage/libraries.py`,
`config/models.py`, `api/routes/system.py`, CLI, `docs/operations/`, tests.

**Tests**

- The per-library budget stops one library and not the others. The global budget stops all
  of them. Both recover when the window moves on.
- A pause survives a restart, and no Apple call happens before it ends.
- One revoked poll gives `degraded`. Two in a row give a purge: rows, history and the cache
  directory are gone, and other libraries are untouched.
- The kill switch purges caches and makes no Apple calls.
- Key rotation: every library decrypts under the new key, and the old key is no longer
  needed.
- `/status` contains no secrets: a synthetic-token scan of the whole response.

**Nate verifies after merge**

- Turn off the test album's link in Photos. Within 2 hours the library shows `revoked`, its
  cache directory is gone, and its display gets 503.
- Turn the link back on and run `library set-link`. The library syncs again.
- `/status` shows budget use well under the limits after a day.
- Run `key rotate` on a copy of the database, and check that the libraries still sync.

## SS: Legacy shared albums (`ss` provider)

Issue #157. Lets a family use a legacy "Public Website" shared album link without upgrading
the album. Identity, the revoke rule and the manual check results are in ADR-0013, "Legacy
provider `ss`" (Accepted).

**Scope**

- **SSa.** `scripts/sharedstreams_manual_check.py`, the ADR-0013 draft section and this
  roadmap entry. No package code and no tests; the script is not imported.
- **SSb.** New `providers/sharedstreams.py`: partition host, one 330 follow, complete
  listings, derivative choice, download-host allowlist and error mapping. Synthetic fixtures
  and unit tests. Not wired in.
- **SSc.** The reference provider contract suite runs over both `ck` and `ss`.
- **SSd.** `security/share_link.py` accepts the legacy form. The provider factory takes the
  library and picks the provider. Operator docs, the album-owner notice and ADR status are
  updated. This is the only part that changes runtime behavior and needs a deploy.
- **Follow-up fix (2026-12-16).** The provider never sends a `streamCtag`. Every poll is one
  full listing (ADR-0013, "Never send a streamCtag"). Needs a deploy.

**Rules**

- SSb does not start until Nate has run the SSa check and its output is recorded; the plan
  is re-checked against that output first.
- No part calls Apple in CI or from a development session.
- Album name, people's names, captions, the token and download URLs are never stored, logged
  or put in an error.

**Nate verifies**

- After SSa: run the check script against the family album and record its output (counts and
  yes/no only) for issue #157.
- After SSd: add a library with the legacy link, see it sync, point a display at it, and see
  `/status` show the library as `ok` with budget use under the limits.

## Out of scope

- Videos and the video part of Live Photos; a Live Photo's still image is shown as a normal photo (ADR-0014, 2026-12-06).
- Per-family admin, logins or self-service.
- Paid tiers, public signup and billing.
- Moving Beck Family off the local folder.

These match ADR-0014's out-of-scope list, except legacy "Public Website" albums, which moved
into scope with the SS milestones (ADR-0013, "Legacy provider `ss`"). Any of the rest needs a
new ADR, or an amendment, first.

## Known tech debt

### Reference-photo IDs live in the `content_hash` column

Resolved by RM8 (issue #146): schema v11 renames the column to `photo_key`. The notes below
are kept as the plan it followed.

- **What.** Reference rows store their `Photo.id` (`ck-<sha256 hex>`) in
  `photos.content_hash` (ADR-0013, "Where `Photo.id` is stored"). For those rows the column
  holds no content hash, so its name misleads anyone reading the schema or a query.
- **Why it was deferred.** `photo_history.photo_id` references `photos(content_hash)`.
  Renaming the column touches every photo query and that foreign key, with no behavior
  change, so it was kept out of RM1–RM7.
- **When.** A follow-up milestone, **RM8**, after RM7 merges and reference mode has run in
  production for a while. It is a single-purpose PR, and it should not be combined with
  feature work.
- **Migration it needs.**
  - Schema v11 (v10 is the current schema; AD2 added `displays.token_ciphertext`), one new
    step in `_STEPS`. The usual `<db>.v10.bak` backup runs first.
  - `ALTER TABLE photos RENAME COLUMN content_hash TO photo_key`. SQLite (3.25 or later)
    updates the foreign key in `photo_history` to match, and PostgreSQL accepts the same
    statement.
  - Rename the plain index `idx_photos_content_hash` to `idx_photos_photo_key` (SQLite has
    no `RENAME INDEX`, so drop and create; the column's unique autoindex follows the rename
    by itself), and update `SCHEMA_SQL`, every repository query, the
    domain mapping, `CLAUDE.md`, ADR-0012's and ADR-0013's column names (as pointers), and
    `docs/operations.md`.
  - Tests: the fresh-vs-migrated schema test for v11; every photo ID and history row survives
    the migration; `PRAGMA foreign_key_list(photo_history)` names `photo_key`.
- **Size:** M (mostly mechanical, but it touches every photo query).
