# ADR-0013: Provider-Scoped Photo Identity

- Status: Accepted
- Date: 2026-12-05
- Amends: ADR-0012 (identity rule, rule 2 wording, and the detached-row rule)

## Context

FrameFlow will show photos from iCloud Shared Albums without storing their originals
("reference mode", ADR-0014). The server keeps IDs and metadata. It asks iCloud for a fresh
download URL only when it has to render a display JPEG.

ADR-0012 defines identity for the local folder provider:

- `Photo.id` is the SHA-256 of the file's bytes, stored as `photos.content_hash` (renamed
  `photos.photo_key` in schema v11, issue #146), for the photo's whole life.
- A stored row's content hash is never rewritten.
- `source_path IS NULL` means a photo is detached. Repository reads ignore detached rows,
  so `Photo.source_path` stays non-optional.

None of this works for a photo FrameFlow never downloads in full:

- There are no original bytes to hash.
- There is no `source_path`, so every reference row would look detached.

What the iCloud research (spike 2, 2026-12-05) found about OS 27 share links:

| Finding | Tag |
|---|---|
| Each photo is a `CPLMaster` record (image and renditions) plus a `CPLAsset` record (album entry, dates, orientation) that points to its master. | Verified |
| The `CPLMaster` record name is a 28-character base64-like string. For 8 of 8 photos it is equal to the record's `resOriginalFingerprint`. | Verified |
| Record names, change tags, rendition checksums and the sync token were identical across two full listings 11.4 minutes apart. | Verified |
| The record name is a fingerprint of the original's content: the same image gives the same name, and different content gives a new name. | Inferred. Apple does not document it. |
| Rendition checksums (`fileChecksum`) are opaque. They are not SHA-1 or SHA-256 of the bytes. | Verified |
| Signed download URLs expire about 15 minutes after they are issued, then return `410 Gone`. | Verified |

## Decision

### 1. Local identity is unchanged

For the `local` provider, ADR-0012 stands as written:

- `Photo.id` is the SHA-256 of the file.
- The sync rules are unchanged: free the path, reattach by hash, otherwise insert.
- The detached rule (`source_path = NULL`) is unchanged.
- Beck Family stays on the local folder, so its IDs and display history do not move.

### 2. Reference identity comes from (provider, library, provider asset ID)

For a reference provider, `Photo.id` is a deterministic string built from three parts:

- `provider`: a short fixed name, for example `ck` for OS 27 CloudKit share links. Legacy
  "Public Website" albums use `ss` (see "Legacy provider `ss`" below).
- `library_id`: the FrameFlow library the photo belongs to (ADR-0014).
- `provider_asset_id`: the provider's stable asset ID. For `ck` it is the `CPLMaster` record
  name.

**Cache-safe form:** `<provider>-<sha256 hex of "<provider>\n<library_id>\n<provider_asset_id>">`.

- Example shape: `ck-3f9a…` (3 + 64 characters).
- The record name contains `/` and `+`, which cannot appear in file names or URL paths.
- Hashing gives a fixed-length ID made only of `[a-z0-9-]`. It also keeps the provider's raw
  ID out of URLs, logs and cache paths.
- The display cache keys on `Photo.id`: today `display/…/{id[:2]}/{id}.jpg`. With the prefix,
  `id[:2]` would always be `ck`. ADR-0014 adds a per-library directory, and the shard uses
  the hash part.
- The prefix keeps a reference ID from ever colliding with a 64-hex-character local ID.

The raw `provider_asset_id` is stored in its own column. The repository uses that column to
match rows during sync. `Photo.id` is the identity that history and the cache use.

### 3. The provider asset ID is treated as a content fingerprint

FrameFlow relies on these behaviors of the provider asset ID within one library:

- **The same photo keeps the same ID.** Verified across two listings 11.4 minutes apart.
- **Edited or different content gets a new ID.** Inferred, because the ID equals
  `resOriginalFingerprint`. Apple does not document this, and no edit has been tested.

If either assumption turns out to be false, the failure is contained to that library:

- **An edit keeps its old ID.** The display JPEG is stale. The sync must also compare the
  rendition's `fileChecksum` and change tag, and re-render when either changes. This is
  cheap, because sync already receives both.
- **An ID changes without a content change.** The photo appears to be new, and its display
  history restarts. That costs fairness in rotation, not correctness.

The contract tests for the provider record this assumption as an explicit fixture case:
"same fingerprint in two listings means same photo".

No separate spike tests an edit before the build (Nate, 2026-12-05). The fingerprint stays
Inferred, and containment is the checksum and change-tag re-render plus the anomaly guard
(see "Consequences"). The first real edit is checked after RM5 merges: Nate edits one photo
in the FrameFlow Test album (a crop or a filter) and waits one sync. The result is recorded
below.

#### Edit check (recorded after RM5)

| Question | Result |
|---|---|
| Did the edited photo's provider asset ID change? | Not yet checked |
| Was the cached display JPEG re-rendered? | Not yet checked |
| Was the photo's display history kept? | Not yet checked |

If the ID changes on edit, the photo restarts its history, as for an edited local photo
(ADR-0012). If the ID stays the same, the checksum rule re-renders the JPEG and history is
kept. Either outcome is acceptable. The record turns "Inferred" into a tested fact.

### 4. A stored provider asset ID is never rewritten

This is ADR-0012 rule 2, restated for reference rows:

- A stored row's `provider_asset_id`, and so its `Photo.id`, never changes.
- A new provider asset ID is a new photo, with a new row and no history.
- Sync matches rows by `(library_id, provider_asset_id)` and never by position, file name or
  date.

### 5. Reference rows have an explicit available / removed rule

For reference rows, `source_path` is always `NULL`. It no longer marks detached rows.
Instead:

- **Present.** The asset is in the latest listing: `available = 1`.
- **Removed from the album.** The listing marks it deleted, or a full re-list no longer
  contains it:
  - if the row has display history, set `available = 0` and keep the row;
  - otherwise delete it.
  - Either way, delete its cached display JPEG (ADR-0014, purge rules).
- **Reappears.** The same `provider_asset_id` shows up again: set `available = 1` again, and
  its history is still there.
- **Temporary fetch failures are not stored.** Examples: a `410` after re-lookup, a decode
  error, or throttling. They go into an in-memory failure set like today's
  `DisplayFailures`, so one bad request cannot make a photo permanently unavailable.

Repository reads select rows by provider kind:

- **Local rows:** `available = 1 AND source_path IS NOT NULL`. This is today's rule.
- **Reference rows:** `available = 1`.

The domain model expresses where a photo lives as a source value: a local path, or a
provider reference. `Photo.source_path` is no longer a non-optional field on every photo.

### 6. No cross-provider merging

- A photo from the local folder (SHA-256 identity) and the same photo from a shared album
  (fingerprint identity) are two different photos, each with its own history.
- FrameFlow never tries to prove two IDs are the same image. Proving it would mean
  downloading every original, which is the cost this decision exists to avoid.

### 7. Per-library namespaces

- `Photo.id` includes `library_id`. The same iCloud photo shared into two families' albums
  is two photos, one per library.
- This keeps tenants isolated. It also avoids revealing that two families share a photo.
- Uniqueness rules are scoped by library: `(library_id, provider_asset_id)` is unique for
  reference rows.

### Legacy provider `ss` (Accepted, issue #157)

- Status of this section: **Accepted** (2026-12-15), after the manual check
  (`scripts/sharedstreams_manual_check.py`) ran against one real album of a few thousand
  items. The results are in "Manual check results" at the end of this section. The link
  parser accepts legacy links, and `library add` stores them with provider `ss`.
- Amended 2026-12-16: the `streamCtag` "unchanged" poll is removed. See "Never send a
  streamCtag" below.
- Scope: legacy "Public Website" shared album links (`https://www.icloud.com/sharedalbum/#…`),
  read through the sharedstreams API. Nothing here changes `local` or `ck`.

**Identity.** The formula in rule 2 is used unchanged, with `provider = ss` and
`provider_asset_id = photoGuid`:
`ss-<sha256 hex of "ss\n<library_id>\n<photoGuid>">`. The raw `photoGuid` is stored only in
`provider_asset_id`, never in URLs, logs or cache paths.

**Rule 3 does not apply.** A `photoGuid` names an entry in the album. It is not a fingerprint
of the image.

- **An edit that keeps the guid** is a metadata update. The chosen derivative's checksum is
  the row's `rendition_checksum` and `change_tag`; when it changes, the display JPEG is
  rendered again and history is kept.
- **A photo removed and added again** gets a new guid. It is a new photo with no history.
- **The same image posted twice** is two guids and two photos, as for `ck`.
- Verified on one album: guids are identical across two listings of an unchanged album.

**Rules 4 and 5 apply as written.** "Removed" always means "absent from a complete listing".

- Every `ss` poll is one full listing, sent with a null `streamCtag`. It is complete. The
  API has no change feed that FrameFlow relies on.
- The daily full relist is the same request.
- The 50% anomaly hold applies to `ss` as it does to `ck`. An album that Apple serves as
  empty (see below) is a complete listing with no photos, so it is held and nothing is
  removed.

**Never send a streamCtag.** Added 2026-12-16 (issue #157), after two manual checks.

- **Rule.** No request carries a non-null `streamCtag`, on any path. The only listing body
  is `{"streamCtag": null}`. The value a listing returns is not read, stored or sent back.
  The stored sync token of an `ss` library is always empty. A value that an earlier build
  stored is ignored, and the next applied listing drops it.
- **Finding (Verified, manual checks on 2026-12-15 and 2026-12-16, two legacy albums).**
  After any listing request that sent a non-null `streamCtag`, Apple served that album as
  empty (status 200, a body of a few hundred bytes, no photos) to later requests from the
  same network. That included a plain browser on Apple's own web page for the album. It
  lasted until the owner turned sharing off and on in Photos.
- **Control (one run).** After a sharing toggle, two full listings about 20 minutes apart,
  with no `streamCtag` request in between, both returned every photo.
- **Mechanism: unknown.** A cursor that Apple keeps per client is Inferred, not verified.
  The rule does not depend on the mechanism.
- **What this replaces.** This section first had a poll that sent the stored `streamCtag`
  and read an answer with no photos as "unchanged". That answer was the empty album
  described here. The poll is removed.
- **Cost.** Every poll is a full listing: about 15 to 25 seconds of server time, in one
  response whose size grows with the album. Listings keep their own 60-second timeout.
- **Recovery for an album that already went empty.** The owner turns sharing off and on in
  Photos. If that gives a new link, the operator runs `library set-link`. The steps are in
  `docs/operations/reference-mode.md`.

**Rule 6, restated.** Moving a family between providers restarts display history:

- local folder to `ss`: new IDs, new history;
- `ss` to `ck` (the owner upgrades the album): new IDs, new history. The old library is
  removed with `library remove`, not converted.

**Rule 7 applies as written.**

**Revoked links: an inferred, narrow mapping.** Apple does not document what a turned-off
legacy link answers, and the family album cannot be turned off to test.

- `LinkRevoked` is raised only for a 404 on a full listing, and only at a partition host
  that an earlier successful listing confirmed. A partition move (330) is never a revoke.
- At any other host, and on every fetch call, a 404 is "provider unavailable".
- The 404 is a stand-in for a disabled link, not proof. The manual check (2026-12-15, one
  real album) saw it for a token that names no album; the random-token probe was not run. If
  a disabled link answers something else, it shows as "provider unavailable", and the
  operator removes the library by hand.
- The two-poll confirmation before a purge (ADR-0014) still applies.

**Not read.** Album name, owner and contributor names and captions are in the listing body.
They are never bound to a variable, stored, logged or put in an error.

**Manual check results.** One run on 2026-12-15 against one real album of a few thousand
items. Each line is **Verified on one album** unless it says otherwise. No count, name or
link from that album is recorded in this repository.

- **Token.** The token is the whole link fragment, including one `_`. Sending only the part
  before the `_` was answered "not found". The rule is `^[A-Za-z][0-9A-Za-z_]{9,127}$`, with
  no fixed length assumed.
- **Partition.** The host computed from the token answered directly; no move (330) was seen.
  The partition characters (the second character for a token that starts with `A`, otherwise
  the second and third) are read as base62, so an `_` there is a refused link.
- **Listing size and time.** One full listing is one response of roughly 2 MB. Full listings
  took about 16 to 23 seconds; one repeat listing of the same album soon after was fast.
  Treat the time as variable and server-side, not tied to album size. Listings therefore get
  their own 60-second timeout, and the fetch path never lists.
- **Answer to a `streamCtag` request (corrected 2026-12-16).** A listing sent with the
  `streamCtag` from the last full listing came back with no photos and a body of a few
  hundred bytes. It was first read as "unchanged". It was the album being served empty: see
  "Never send a streamCtag" above.
- **Renditions.** Every photo had two: a small one and a large one, keyed by their long edge.
  The 1920 rule picks the large one. A lookup for one guid returned an address for each, good
  for about 20 minutes.
- **Guids.** The set of `photoGuid` values was identical across two listings.
- **Videos.** Videos are marked in the listing and are skipped. No other media type was seen.
- **Unknown token.** A token that names no album was answered 404 with no body, at the
  computed host. This is the stand-in revoke status in "Revoked links" above. A really
  turned-off link has not been tested.
- **Needs verification: decoded size differs from the listed size.** The one downloaded image
  had no EXIF orientation tag, and its decoded pixel size did not equal the width and height
  the listing gave for it. The cause is unknown (swapped or scaled). The row stores the
  listed size; the display JPEG is rendered from the decoded image, so the listed size does
  not shape what is shown. The post-deploy check looks at one portrait photo on a display.

### Where `Photo.id` is stored

- `photo_history.photo_id` references `photos(content_hash)` today. Reference rows store
  their `Photo.id` in that same column, so history needs no change.
- Renaming the column (for example to `photo_key`) is deferred. It would touch every query
  and the history foreign key for no behavior change. It is tracked as known tech debt in
  the build plan (`docs/roadmap/reference-mode.md`).
- Done in RM8 (issue #146): schema v11 renames the column to `photos.photo_key`, and
  `photo_history.photo_id` references `photos(photo_key)`. No behavior change.
- The schema step (v7) is specified in the build plan, not here.

### Changes to ADR-0012's text (applied on acceptance, 2026-12-05)

ADR-0012's header was updated and pointers were added, matching how ADR-0010 records
ADR-0011's amendments. ADR-0012's body was not otherwise rewritten:

- Status line: `Accepted (issues #116, #117). Identity, rule 2 wording and the detached rule
  amended by ADR-0013 for reference providers.`
- After the first paragraph of "Decision", add: "This applies to the `local` provider.
  Reference providers use provider-scoped identity (ADR-0013)."
- In "Consequences of the rules", replace "`Photo.source_path` stays non-optional in the
  domain" with: "For local rows, `source_path` is required. Reference rows have no path
  (ADR-0013)."
- `CLAUDE.md`, "Established Architectural Decisions": the same two qualifications.
- `adr/README.md`: this ADR is listed in the index.

## Consequences

- **Easier:**
  - Reference photos get stable identity, rotation history and display JPEG caching with
    no bytes downloaded at sync time.
  - A photo is downloaded only when its display JPEG has to be rendered.
  - Local photos are unaffected.
- **Harder:**
  - Two identity schemes live side by side, and every repository read must handle both
    kinds of row.
  - `Photo.source_path` stops being universal. Code that assumes it exists must move to the
    source value: the serve loop, `DisplayImageCache._render`, `/photos/next` and
    `/photos/{id}/thumbnail`.
- **Accepted risk:**
  - Identity rests on an undocumented Apple behavior: the record name being a content
    fingerprint.
  - Rule 3 bounds the damage: a stale JPEG, or a lost history for one library.
  - A provider-side ID scheme change would show up in sync as "everything removed,
    everything new". The sync worker must treat a listing that replaces more than half of a
    library as an anomaly, log it, and hold the change until the operator runs
    `frameflow admin library accept-sync <slug>`, rather than delete history. The 50%
    threshold and the hold were confirmed by Nate on 2026-12-05.
- **Deferred:**
  - Legacy album identity: no longer deferred. See "Legacy provider `ss`" above (Accepted,
    issue #157).
  - Videos and Live Photos.
  - Renaming `content_hash` (known tech debt in the build plan). Done in RM8 (schema v11,
    issue #146).
  - Merging a family's history if it later moves between providers.

## Rejected alternatives

- **Hash every rendition at sync time** and keep SHA-256 identity everywhere. This needs a
  full download of every photo on every new listing: about 3,000 × 1 MB per family. That is
  the traffic and the Apple request budget the design exists to avoid. It would also tie
  identity to whichever rendition Apple serves, which can change without the content
  changing.
- **Use the `CPLAsset` UUID as the ID.** It identifies the album entry, not the image. The
  same image added twice would be two photos, and the UUID says nothing about content.
- **Use the raw record name as `Photo.id`.** It contains `/` and `+`, which are unsafe in
  file names and URL paths. It carries no provider or library, so two families sharing a
  photo would collide.
- **Store signed URLs and serve from them.** The URLs expire about 15 minutes after they are
  issued and return `410 Gone`. They are credentials for the bytes, and storing them adds
  only a cache that is always stale.
- **302-redirect displays to Apple's URLs.** Apple's JPEG renditions carry GPS and EXIF.
  The URL expires in about 15 minutes, skips the 1920 px fit, and puts Apple's signed URL in
  the display's hands. ADR-0014 serves from FrameFlow's own cache instead.
