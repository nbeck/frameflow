# Reference Mode Runbook

Reference mode shows photos from an iCloud Shared Album (ADR-0014) instead of a local folder.
This page is the operator's checklist. Every value here is a placeholder: `<slug>`,
`<display-id>`, `<tag>`, `<old key>`. Never paste a real link, token or key into a ticket, a
chat or this repository.

Commands run in the container, as in [Security Operations](security.md#operator-cli):

```bash
docker compose exec frameflow frameflow admin <command>
```

## Add a family

1. Give the owner the [album owner notice](album-owner-notice.md) and wait for them to agree.
   It says what FrameFlow reads and stores, and which links work (see
   [Link forms](#link-forms)).
2. Check the room: `FRAMEFLOW_MAX_REFERENCE_LIBRARIES` (default 10) caps reference libraries.

   With the [admin page](admin-access.md#add-album) on, steps 3 and 4 are one form:
   **Libraries → Add album** asks for the library ID, name, link and first display ID, stores
   both and shows the display URL. Then go on at step 5.

3. Add the library. The link is read from a hidden prompt, never from an argument:

   ```bash
   docker compose exec frameflow frameflow admin library add <slug> --name "<Family name>"
   ```

   If the owner later turns the link off and on, the URL changes: see
   [Revoked links](#revoked-links).

4. Add a display for it. The token is printed once, so store it then:

   ```bash
   docker compose exec frameflow frameflow admin display add <display-id> --library <slug>
   ```

5. Restart if the sync worker was off for lack of a reference library (it reads the library
   list at startup): `docker compose up -d --force-recreate`.
6. After the first poll (up to about 11 minutes after startup), check `GET /status`: the
   library should be `ok` with a photo count above 0.

### Link forms

`library add` accepts two link forms and picks the provider from the link:

| The link starts | Provider | Album |
|---|---|---|
| `https://photos.icloud.com/shared/album/` | `ck` | Current shared albums |
| `https://www.icloud.com/sharedalbum/#` (with or without `www.`) | `ss` | Older ("legacy") shared albums with Public Website turned on |

- Paste the whole link, including everything after the `#`. A legacy link that is cut short
  is refused.
- A library keeps its provider. `set-link` takes a new link of the same form only. To change
  form, add a new library (see [Move a family to a legacy album](#move-a-family-to-a-legacy-album)).
- Videos in either kind of album are skipped; `/status` counts them in `skipped_videos`.

## Legacy shared albums

A legacy album (`ss`) is read from Apple's shared streams service, not CloudKit. What differs:

- **Every poll is one full listing.** That is one request, or two when Apple moves the
  album to another server. Expect about 15 to 25 seconds of Apple's server time per poll,
  in one response whose size grows with the album. It runs on the sync worker's own thread,
  so displays keep showing cached photos meanwhile. The log line for a poll shows
  `complete=True` and the photo count.
- **FrameFlow never asks "has the album changed?".** That request carries a marker called
  `streamCtag`. After a request with one, Apple served the album as empty to every later
  request until the owner turned sharing off and on (ADR-0013, "Never send a streamCtag").
  Do not send one with another tool either. See
  [A legacy album that went empty](#a-legacy-album-that-went-empty).
- **Showing a photo that is not cached yet costs two requests:** one for a download address
  and one for the image.
- **Budgets and pauses are shared** with `ck` libraries: the same per-library and global
  limits, and one pause for every library.
- **Revoke detection is narrower** than for `ck`. See [Revoked links](#revoked-links).

### A legacy album that went empty

Apple can serve a legacy album as empty: the listing succeeds and has no photos. Versions
before the `streamCtag` fix caused this with their own polls.

**Signs.** `GET /status` shows the library `degraded` with the reason `anomaly`, and
`last_outcome` is `held_anomaly` poll after poll. The album's own web page shows no photos
in a browser. FrameFlow holds the empty listing, so no photo is removed and displays keep
showing cached photos. A library that has not synced a photo yet is not held: it shows `ok`
with a photo count of 0.

**Recovery.**

1. Do **not** run `accept-sync` or press **Accept held sync** on the admin page. It would
   apply the empty listing and remove the library's photos.
2. Make sure the running version has the fix (see the changelog). An older version empties
   the album again at its next poll.
3. Ask the owner to turn the album's Public Website setting off and on in Photos.
4. If the link is the same, do nothing more. If the owner got a new link, replace it with
   **Replace link** on the library's [admin page](admin-access.md#library-actions), or:

   ```bash
   docker compose exec frameflow frameflow admin library set-link <slug>
   ```

5. After the next poll, check `GET /status`: the library is `ok` and the photo count is
   back.

## Move a family to a legacy album

Use this to move a family from the local folder, or from a `ck` library, to a legacy album
link. A library cannot change provider in place, and display history does not move with it
(ADR-0013).

1. Add a new library with the legacy link at the hidden prompt (steps 1 to 3 of
   [Add a family](#add-a-family)). `library list` shows it with provider `ss`.
2. Add a display for the new library under a **new** display ID, and store its token:

   ```bash
   docker compose exec frameflow frameflow admin display add <new-display-id> --library <slug>
   ```

3. Wait for the first poll, then check `GET /status`: the library is `ok`, the photo count
   is above 0, and `budget_library_used` is small.
4. Change the URL on the screen to the new display ID and token. Rotation starts fresh, so
   photos shown recently may show again.
5. When the screen is showing the album, retire the old source:
   - a local display: remove its entry from `FRAMEFLOW_DISPLAY_TOKENS` and recreate the
     container. The `default` library and the local folder stay; they cannot be removed.
   - a `ck` library: `library remove <old-slug>`.

## Remove a family

Use **Remove library** on the library's [admin page](admin-access.md#library-actions), or:

```bash
docker compose exec frameflow frameflow admin library remove <slug>
```

It asks you to type the library ID. It deletes the library's photos, history and displays in
one transaction, then its display cache. Delete the screen's URL on the display too. Ask the
owner to stop sharing the album if they have not already.

## Apple throttling and budgets

FrameFlow counts every request it makes to Apple, in a sliding hour:

- `FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR` (default 120) for each library, and
- `FRAMEFLOW_APPLE_BUDGET_PER_HOUR` (default 600) for all libraries together.

A library over its budget, or every library when the global budget is spent, is **cache-only**
until the oldest requests leave the hour: it still shows cached photos and makes no Apple
call. Counts are kept in memory, so a restart forgives a spent budget. One listing can
overshoot a limit by its own request count (a full `ck` re-list is about 30 requests; an `ss`
listing is one or two), and the next check then holds everything.

If Apple answers that FrameFlow is going too fast, every library pauses together. The pause
is stored in the `apple_pause` row, so it **survives a restart**. A longer pause is never
shortened. Nothing needs doing: it ends by itself.

`GET /status` (admin token) shows, for each reference library, in `libraries[].reference`:

| Field | Meaning |
|---|---|
| `status`, `status_detail` (on the library) | `ok`, `throttled`, `degraded` or `revoked`, and the reason, such as `link_revoked` or `anomaly` |
| `budget_library_used`, `budget_library_limit` | Apple requests this library made in the last hour, and its cap |
| `budget_global_used`, `budget_global_limit` | The same for all libraries together |
| `apple_paused_until` | When the shared Apple pause ends (UTC, ISO 8601), or `null` |
| `cache_bytes`, `cache_files` | Size and count of the library's cached display JPEGs |

`/status` never shows a link, token, key, URL or asset ID. If `budget_library_used` sits near
the limit hour after hour, raise the per-library setting in the env file and recreate the
container.

## Revoked links

When the owner stops sharing or deletes the album, Apple tells FrameFlow the link is gone.

1. **First poll:** the library becomes `degraded` with the reason `link_revoked`. Nothing is
   deleted yet, in case it was a one-off answer.
2. **Confirming poll, 15 minutes later:** if Apple says it again, the library becomes
   `revoked`, and FrameFlow deletes its photos, display history and cached JPEGs. The library
   row and its (dead) link stay. A revoked library is no longer polled, and its displays get
   `503` with `Retry-After: 300`.
3. **How long:** at most about 87 minutes from the link going dead to the purge, at the
   default one-hour interval.

Only sync polls count. A revoked answer on a display request never purges anything.

**Legacy albums (`ss`).** Apple does not document what a turned-off legacy link answers.
FrameFlow treats "not found" on a full listing as revoked, and only at the server that an
earlier listing of that library succeeded on. So:

- "Not found" before a library's first successful listing, or straight after Apple moved the
  album to another server, is **not** treated as revoked. The library keeps its photos and
  the poll is tried again.
- If a turned-off link answers anything else, the library is never purged by itself.
  `last_outcome` in `/status` stays `failed` poll after poll. Confirm with the owner, then
  run `library remove <slug>`.

To bring a family back, ask the owner to turn the link on again and send it. Turning a link
off and on in Photos gives a new URL, and the old one never works again, so always replace
it. This resets the library and lists the album again. Use **Replace link** on the library's
[admin page](admin-access.md#library-actions), or:

```bash
docker compose exec frameflow frameflow admin library set-link <slug>
```

## Rotate the link key

Rotation re-encrypts every stored link under a new `FRAMEFLOW_LINK_KEY`. Do it if the key may
have leaked, or on a schedule. The container must be **stopped**: the command takes a write
lock on the database and refuses to run beside the server.

The command reads the old key from `FRAMEFLOW_LINK_KEY` and asks for the new key at a hidden
prompt. It never takes a key as an argument, and it prints only counts and key versions.

1. Generate the new key and keep it in your password manager (see
   [Generate and store the key](security.md#generate-and-store-the-key) for the command):

   ```bash
   python3 -c "import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())"
   ```

2. Stop the container: `docker compose down`.
3. Check first, with nothing written:

   ```bash
   docker run --rm -it \
     -v frameflow-data:/app/data \
     --env-file ~/frameflow/frameflow.env \
     frameflow:<tag> \
     frameflow admin key rotate --dry-run
   ```

   Paste the new key at the prompt. Expect
   `dry run: <n> links and <m> display URLs would be rotated from key version 1 to 2; nothing written`.
4. Run it for real: the same block without `--dry-run`. It copies the database to
   `frameflow.db.keyrot-v<old version>.bak` in the volume (never overwriting a backup; it
   refuses if that file exists), then rewrites every link and every stored display URL in one
   transaction. If any of them fails to decrypt, or any write fails, nothing is changed.
   Expect `rotated <n> links and <m> display URLs from key version 1 to 2`. It refuses stored
   values that use mixed key versions.
5. Swap the key: edit `~/frameflow/frameflow.env` and replace the `FRAMEFLOW_LINK_KEY` value
   with the new key. Keep the old key until step 6 passes.
6. Start: `docker compose up -d`, then check `docker compose logs frameflow` shows no
   `FRAMEFLOW_LINK_KEY` error and `GET /status` lists every library.

**No terminal?** Set `FRAMEFLOW_LINK_KEY_NEW=<new key>` for the command instead of the
prompt (`-e FRAMEFLOW_LINK_KEY_NEW` in the `docker run` block, with the value exported in
your shell, not typed into the command). If you put it in the env file, **remove it again**
after rotating.

**Between steps 4 and 5** the database holds the new key's links while the env file still
has the old key. FrameFlow refuses to start (it names the library, never a secret). Finish
step 5, or roll back:

**Roll back.** With the container stopped, put the backup in place and keep the old key in
the env file:

```bash
docker run --rm -v frameflow-data:/app/data frameflow:<tag> \
  sh -c 'cd /app/data && for s in "" -wal -shm -journal; do \
           [ ! -e frameflow.db$s ] || mv frameflow.db$s frameflow.db.rotated$s || exit 1; done && \
         cp frameflow.db.keyrot-v<old version>.bak frameflow.db'
```

The loop moves the database's `-wal`, `-shm` and `-journal` files too: SQLite could apply a
leftover one to the restored file and corrupt it.

Then start the container. Display history written since the rotation is lost. Delete the
`.keyrot-v<old version>.bak` file once you no longer need it: it holds links encrypted under
the old key.

## Turn reference mode off and on

To turn it off in an emergency (a leaked display URL, an Apple complaint), set
`FRAMEFLOW_MAX_REFERENCE_LIBRARIES=0` in the env file and recreate the container:

```bash
docker compose up -d --force-recreate
```

- No sync worker starts and nothing calls Apple.
- Startup deletes the reference display caches. Library rows, encrypted links, photo rows and
  display history are **kept**.
- A display of a reference library gets `503` with `Retry-After: 300`. Local displays are
  unaffected.
- `library add` is refused, because the cap is 0.

To turn it back on, set the value back (default 10) and recreate the container. The worker
resumes, lists each album again, and displays refill their caches as they are shown.
