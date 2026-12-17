# ADR-0014: Multi-Library Hosting for Family and Friends

- Status: Accepted. Operator admin page and table display token storage amended by
  ADR-0015.
- Date: 2026-12-05
- Amends: ADR-0011 (display tokens become per library and may live in the database)
- Depends on: ADR-0013 (provider-scoped photo identity)

## Context

Nate wants one FrameFlow instance, hosted by him, that shows photos to displays in other
families' homes. Each family shares an iCloud Shared Album link. The instance is free, and it
is for family and friends only: no payment and no public signup.

Spike 1 (Path A, an osxphotos export on Nate's Mac) cannot serve other families, because it
needs each family's own Mac and Photos login. Spike 2 (2026-12-05) tested OS 27 share links
directly:

- **Album link token.** The link carries a token. With it, an anonymous `resolve` call
  returns a 20-minute access token, and then `changes/zone` lists every photo. Verified.
- **On-demand URLs.** One `records/lookup` by stored ID returns fresh signed URLs, in about
  0.5 s warm or 1.2 s cold. The URLs expire about 15 minutes after they are issued and then
  return `410 Gone`. Verified.
- **Sync token.** A stored sync token gives cheap incremental listings: 0 changes cost one
  341-byte request. Verified.
- **GPS in Apple's renditions.** Apple's JPEG renditions keep GPS and EXIF. FrameFlow's own
  render strips all EXIF and fits the image to 1920 px in 20–120 ms. Verified.
- **Rate limits.** Apple publishes no numeric limits. CloudKit returns `THROTTLED` with a
  `retryAfter` that can exceed a day, and there is no API to shorten it (TN3162). Verified.
- **Who fetches DAKboard images.** DAKboard fetches images from the display device on the
  home network, not from DAKboard's cloud. Verified 2026-11-29, checklist H2 in
  `docs/operations/display-setup.md`. This corrects spike 2's finding Q6.
  - Display tokens therefore live in the family's DAKboard config and on the device, not on
    DAKboard's servers.
  - Apple sees only FrameFlow's server, never the displays.

Nate's decisions (2026-12-05):

- **No originals on the server.** It keeps IDs and metadata only, plus a capped cache of
  1920 px display JPEGs with all EXIF and GPS removed. A family's cache is purged when its
  link is revoked or the family is removed.
- **Serving.** FrameFlow serves from that cache and fetches from Apple on a miss. It never
  302-redirects to Apple.
- **First provider: OS 27 share links (CloudKit).** Legacy "Public Website" albums fit the
  provider interface and were added later as provider `ss` (ADR-0013, "Legacy provider
  `ss`", issue #157).
- **Beck Family stays on the local folder.**
- **Setup is operator-only in v1.** Nate adds families, links and displays.

## Decision

### Libraries

A **library** is one photo source that displays rotate through.

- The existing local folder is library `default`. `photos.library_id` already exists; the
  sync worker sets it to `"default"`.
- Each family's shared album is one reference library.

A new `libraries` table holds one row per library:

| Column | Meaning |
|---|---|
| `id` | Short operator-chosen slug, `^[a-z0-9-]{1,32}$`, for example `smiths`. It is also used in cache paths. |
| `name` | Display name for the operator. |
| `provider` | `local`, `ck`, or `ss` for legacy albums (ADR-0013, "Legacy provider `ss`"). |
| `link_token_enc` | Encrypted album link token. `NULL` for `local`. |
| `provider_state` | JSON: zone ID, partition host, sync token. No secrets. |
| `status` | `ok`, `degraded`, `revoked` or `throttled`. |
| `status_detail` | A short reason. It never contains a token or URL. |
| `throttled_until`, `last_synced_at` | Timestamps. |
| `created_at`, `updated_at` | Timestamps. |

The anonymous access token and signed URLs are held in memory only and never stored.

### Isolation

- **Queries.** Every repository read and write that touches photos or history is scoped by
  `library_id`. There is no "all libraries" read path on display routes.
- **Displays.** Each display is bound to exactly one library. Rotation candidates come only
  from that library. A display cannot name a library in its request; the server looks it up
  from the display.
- **Cache paths.** The cache is partitioned per library:
  `display/max1920-q85-v1/<library_id>/<id shard>/<Photo.id>.jpg`. Revoking or removing a
  family deletes one directory. Local photos move into `default/`, and a one-time move or
  regeneration is part of the build plan.
- **Logs and `/status`.** These name libraries by ID. They never include link tokens, signed
  URLs, anonymous tokens or raw provider asset IDs.

### Display cache cap and purge

- **Per-library cap.** `FRAMEFLOW_REFERENCE_CACHE_MAX_MB`, default 1024. When a library goes
  over the cap, the least recently served JPEGs are evicted first. Spike 2 measured
  215–585 KB per display JPEG, about 0.6–1.8 GB per 3,000 photos. With the default of 10
  libraries, the worst case is about 10 GB. Nate kept the 1 GB default on 2026-12-05: the
  Mac mini has about 357 GiB free.
- **Contents.** Only FrameFlow's own 1920 px, quality-85 JPEGs, with EXIF, GPS and XMP
  removed. Apple's originals and renditions are never written to disk. They are fetched into
  memory, rendered, and dropped.
- **Purge on revoke.**
  - **When it happens.** A library is marked `revoked` when its link stops resolving: the
    link is turned off, or the album is deleted.
  - **Grace period.** The library stays `degraded` for one more poll in case the failure is
    transient. Then it moves to `revoked`, and its cache directory and photo rows are
    deleted.
  - **Stated bound.** Cached photos are deleted **within 2 hours** of the owner turning the
    link off: at most a 60-minute poll interval plus jitter, plus one confirming poll.
    Nate kept this bound on 2026-12-05.
- **Purge on removal.** When the operator removes a family, the same command deletes the
  library row, its photos, history, displays and cache directory, synchronously.
- **Photo removed from the album.** That photo's cached JPEG is deleted at the sync that
  sees the removal (ADR-0013, rule 5).

### Link tokens are credentials

An album link token lets its holder view the album. For OS 27 links it may also allow adding
photos (Inferred from Apple Support 108314). It is treated like a password:

- **Encrypted at rest.**
  - AES-256-GCM, keyed by `FRAMEFLOW_LINK_KEY`: 32 random bytes, base64, from the
    environment or a secret store. It is never written to the database or the repo.
  - The library ID is the associated data, so a ciphertext copied to another row fails to
    decrypt.
  - A one-byte key-version prefix leaves room for key rotation. The first rotation tool
    ships with the hardening milestone.
  - This adds one dependency, `cryptography`, approved by Nate on 2026-12-05. Writing
    AES-GCM by hand is not acceptable.
- **Fail closed.** If any reference library exists and `FRAMEFLOW_LINK_KEY` is missing or
  invalid, startup fails with a `ConfigurationError` that names the setting and never the
  value. A local-only instance does not need the key.
- **Never logged.** Provider HTTP code redacts the link token, the anonymous token and
  signed URLs before logging. Spike 2's client did this, and its log was verified clean.
  A test asserts that none of them appears in any captured log line or exception message.
- **Never returned by the API.** `/status` and any admin output show only
  `link: set, last synced <time>, status <status>`.
- **Redacted in errors.** Provider exceptions carry the HTTP status and Apple's
  `serverErrorCode`, never the request URL. Apple's error bodies are recorded only after the
  same redaction.
- **Entered on stdin.** The operator CLI reads the share link from stdin or a prompt, never
  from a command-line argument, which would land in shell history and `ps`.

### Impact on ADR-0011

- **Display tokens are per display and bound to one library.**
  - Displays for reference libraries are stored in a new `displays` table:
    `display_id`, `library_id`, `token_sha256`, and timestamps.
  - ADR-0011 deferred a database token store "until tokens must change at runtime". The
    operator CLI now changes them at runtime, so that condition is met. Nate confirmed the
    hashed table for reference displays on 2026-12-05.
  - Tokens are generated by the CLI with `secrets.token_urlsafe(32)` and shown once. Only
    the SHA-256 is stored. The tokens are high-entropy, so a plain hash is enough and no
    password KDF is needed.
  - Amended by ADR-0015: table displays also store the token encrypted, for the admin page.
  - Comparison keeps ADR-0011's constant-time digest compare and its identical 401 for
    every failure.
- **`FRAMEFLOW_DISPLAY_TOKENS` keeps working.** Those displays belong to library `default`.
  A `display_id` may not appear in both the environment and the table; startup fails if it
  does.
- **Admin stays one operator token in v1.** It is header-only, unchanged. There is no
  per-family admin login or family-facing UI.
  - The admin page uses Cloudflare Access identity instead (ADR-0015); the bearer token is
    unchanged for the API.
- **Token placement, URL forms, log redaction and 401 behavior** are unchanged.

### Changes to ADR-0011's text (applied on acceptance, 2026-12-05)

ADR-0011's header was updated and pointers were added, matching how ADR-0010 records
ADR-0011's amendments. ADR-0011's body was not otherwise rewritten:

- Status line: `Accepted (issue #105). Token storage for reference-library displays amended
  by ADR-0014.`
- After the paragraph that starts "No `displays` table and no hashed storage", add: "Amended
  by ADR-0014: displays for reference libraries are stored in a `displays` table that holds
  only each token's SHA-256 and the display's library. The operator CLI adds them at
  runtime. `FRAMEFLOW_DISPLAY_TOKENS` still configures displays for the `default` library."
- In "Consequences", the deferred item "hashed or database-backed tokens" becomes "hashed
  or database-backed tokens for `FRAMEFLOW_DISPLAY_TOKENS` displays (reference-library
  displays use the hashed table from ADR-0014)".
- `adr/README.md`: this ADR is listed in the index.

### Apple request budget

FrameFlow is a polite, low-volume client. Spike 2 used 20 requests for a full test.

- **Polling.** Each reference library is polled every 15–60 minutes:
  `FRAMEFLOW_REFERENCE_SYNC_INTERVAL_SECONDS`, default 3600, minimum 900. Each poll gets
  ±20% random jitter, and first polls after startup are spread out, so libraries never poll
  in step. A poll is a `resolve` call (only when the access token is older than about
  18 minutes) plus an incremental `changes/zone`. A full re-list happens only on first sync
  or when the sync token is rejected.
- **Budgets.** Counted in a sliding hour:
  - **Per library:** `FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR`, default 120.
  - **Global:** `FRAMEFLOW_APPLE_BUDGET_PER_HOUR`, default 600.
  - **When a budget is used up:** that library, or every library, is served from cache
    only until the window frees up. A cache miss then picks a cached photo instead.
  - The budget counts every Apple request: resolve, changes, lookup and download.
- **`retryAfter` is honored globally.**
  - A `THROTTLED` response, an HTTP 429, or a 503 with `retryAfter` or `Retry-After` from
    any library pauses all Apple calls for every library until that time.
  - The pause is stored in the database so it survives a restart.
  - Each library is marked `throttled` with the time, and the event is logged at WARNING.
  - FrameFlow never retries a throttled request early.
- **Nothing calls Apple when the cache can answer.** A display request whose selected photo
  is cached makes no Apple call. Apple is called on the request path only for a cache miss,
  and only when budgets and pauses allow. Otherwise a cached photo is chosen.

### Fetching outside the rotation lock

Today `_serve_next` holds `_rotation_lock` while it checks the file and renders. For
reference photos a cache miss costs about 1.0–1.8 s of network time, and holding a
process-wide lock that long would stall every display. So:

1. **Under the lock:** select the next photo from the display's library and check the cache.
   - **Hit:** record history, release the lock, serve.
2. **Miss:** release the lock, then fetch and render with a 10-second timeout:
   - one `lookup`, plus a `resolve` if needed;
   - one download of the JPEG rendition: `resJPEGMed`, else `resJPEGLarge`, else the
     original;
   - render;
   - write the cache file atomically.
3. **Re-take the lock:** record history, then serve.
   - On failure or timeout, record the photo in the in-memory failure set and select again,
     from cached photos only.
4. **Prefetch:** after serving, a background task warms the display's likely next pick, so
   the next request is a cache hit. Prefetch obeys the same budgets and pauses.

The lock now covers selection and history only. Two displays may render the same photo at
the same time. The atomic cache write makes that harmless.

### Degraded mode

When Apple is unreachable, throttled, or out of budget, or a library is `degraded`:

- Displays rotate through that library's cached JPEGs.
- If the library has no cached JPEGs, the display gets today's 503 with `Retry-After: 300`.
- `/status` shows each library's status and reason.

### Host availability

FrameFlow runs on Nate's Mac mini, with FileVault on. Any restart, from a power loss or a
macOS update, stops every family's frames until Nate unlocks the Mac and logs in. OrbStack
and the tunnel start only after a login (deploy guide, `docs/operations/deploy-guide.md`,
section "Keep the Mac available").

While the Mac mini is up but Apple fails, frames keep rotating cached photos (degraded mode,
above).

There is **no uptime guarantee** for other families, and they must be told so. The album
owner notice says it.

### Scope cap

- **Cap.** `FRAMEFLOW_MAX_REFERENCE_LIBRARIES`, default **10**. The operator CLI refuses to
  add a family beyond it. Nate can change it, and the "Accepted risk" section explains why
  the cap exists.
- **Local library.** `default` does not count toward it.

### Out of scope for v1

- **Videos and the video part of Live Photos.** Sync skips them, and they are counted in
  `/status`. A Live Photo's still image is shown as a normal photo. iPhones take Live Photos
  by default, so skipping them would drop most of an album (decided by Nate, 2026-12-06).
- **Legacy "Public Website" albums.** No longer out of scope: provider `ss` reads them
  (ADR-0013, "Legacy provider `ss`", issue #157).
- **Per-family admin.** No logins, no self-service, no family-facing UI.
  - An operator-only admin page is allowed by ADR-0015. Family-facing access is still out of
    scope.
- **Paid tiers, public signup, billing.**
- **Moving Beck Family off the local folder.**
- **Per-library rotation policies.** Every library uses least-recently-displayed.

## Accepted risk: Apple's iCloud terms

FrameFlow would read iCloud Shared Albums through undocumented web endpoints, with a script,
on behalf of album owners who give Nate their link. The iCloud Terms and Conditions (revised
2026-09-14, <https://www.apple.com/legal/internet-services/icloud/>) say:

- **V.B(10):** you agree not to use the Service to "interfere with or disrupt the Service
  (including accessing the Service through any automated means, like scripts or web
  crawlers)".
- **IV.E:** "You agree that you will not reproduce, copy, duplicate, sell, resell, rent or
  trade the Service (or any part thereof) for any purpose."
- **IV.A:** "the Service is designed and intended for personal use on an individual basis."

Spike 2 also found that the endpoints are not documented for third parties. Apple could
change them, throttle them, or block them without notice.

Nate accepts this risk for a free, small, private deployment, with these mitigations:

- **Free.** Nothing is sold, resold or rented, which bears on IV.E.
- **Family and friends only.** There is no public signup, and every library is added by
  the operator with the album owner's knowledge.
- **Capped scope.** At most `FRAMEFLOW_MAX_REFERENCE_LIBRARIES` families, default 10.
- **A request budget far below interactive use**, global `retryAfter` handling, and no
  Apple calls when the cache can answer. This bears on "interfere with or disrupt".
- **Stop if Apple objects.** If Apple asks FrameFlow to stop, or blocks it, Nate turns off
  reference mode. Setting `FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0` stops all reference
  polling and purges every reference library's cache. Library rows and encrypted links are
  kept, so the switch can be undone without re-entering links (Nate, 2026-12-05). Nate then
  tells families to use another source.
- **Album owners know** that a third-party server reads their shared link, and they can
  turn the link off at any time. FrameFlow then purges their cache within 2 hours. Before
  adding a family, Nate gives the album owner the notice in
  `docs/operations/album-owner-notice.md`. It covers what is read and stored, how to stop,
  the purge, the lack of an uptime guarantee, and why the service stays small.

**This is not legal advice.** It records an engineering risk decision for a free,
family-and-friends deployment. Any paid offering, public signup, or growth well beyond the
cap needs a legal review before it is built. The review must cover the iCloud Terms, the
Apple Website Terms, and data-protection obligations for other people's photos.

## Consequences

- **Easier:**
  - Nate can serve families who have no Mac and no FrameFlow of their own.
  - Displays keep working through Apple outages for photos already cached.
- **Harder:**
  - FrameFlow becomes multi-tenant. Every query, cache path and log line must respect
    library boundaries, and tests must prove isolation.
  - A database token store and an encryption key join the operator's duties: back up
    `FRAMEFLOW_LINK_KEY` with the database. Without it, every link must be re-entered.
- **Operational:**
  - One more secret: `FRAMEFLOW_LINK_KEY`.
  - One more CLI: adding and removing families and displays.
  - New `/status` fields.
  - A visible failure mode: libraries that are `degraded`, `revoked` or `throttled`.
- **Risk:**
  - The service depends on an undocumented Apple API, under the terms risk above.
  - An API change breaks every reference library at once. The cache keeps displays
    rotating until a fix ships.
- **Deferred:**
  - The out-of-scope list above.
  - Key rotation tooling, beyond the reserved version byte, until the hardening milestone.
  - Per-library cache sizes chosen by the operator.

## Rejected alternatives

- **302 redirects to Apple's signed URLs.** They leak GPS and EXIF to the display, expire in
  about 15 minutes, skip the 1920 px fit, and give the display a credential for Apple's
  bytes.
- **A proxy with no cache.** Every display request would depend on Apple and add 1–1.8 s.
  An outage or throttle would blank every display.
- **Storing originals or Apple's renditions.** This breaks the "no originals on the server"
  decision and puts other families' GPS-tagged photos on Nate's disk.
- **One FrameFlow instance per family.** Strong isolation, but N containers, N tunnels and
  N upgrades for one operator. Multi-library with strict scoping is less work at 10
  families.
- **Link tokens in the environment**, like display tokens today. Adding a family would mean
  editing `.env` and restarting, and the tokens would sit in plain text next to the
  database backups.
- **An admin HTTP API to add families in v1.** It would move link tokens over HTTP and need
  input validation, auth and audit for a job one operator does a few times a year. A CLI
  inside the container is smaller and keeps the token off the network.
  - Revisited by ADR-0015 for an operator-only page behind Cloudflare Access.
