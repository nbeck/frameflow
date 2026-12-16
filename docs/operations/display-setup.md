# Display Client Setup

This guide covers configuring a display client (DAKboard or any HTTP-capable display) to receive photos from FrameFlow.

## Prerequisites

Before configuring a display client:

- FrameFlow is running and reachable from where the display fetches images. For DAKboard,
  that means a public HTTPS hostname such as a Cloudflare Tunnel (see [Configure DAKboard](#configure-dakboard)).
- At least one photo has been synchronized (`POST /sync` or background sync enabled)
- The display has a token in `FRAMEFLOW_DISPLAY_TOKENS` (see [Security Operations](security.md))

Verify FrameFlow is reachable (no token needed):

```bash
curl https://<frameflow-host>/health
# {"status":"ok"}
```

## Choose a display ID and token

The `display_id` identifies a specific display client. FrameFlow uses it to maintain a separate
rotation history per display, so each screen shows photos in its own sequence.

Use a readable name: letters, digits, hyphens and underscores, 1–64 characters, no spaces.

```
kitchen
office
grandma-living-room
```

The display ID is not a secret. The token is. Generate one token per display:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Add each pair to `FRAMEFLOW_DISPLAY_TOKENS` and restart FrameFlow:

```env
FRAMEFLOW_DISPLAY_TOKENS=kitchen=<kitchen token>,grandma-living-room=<grandma token>
```

A display that is not listed gets `401`.

## Display URL format

```
https://<frameflow-host>/displays/<display_id>/photo.jpg?token=<token>
```

`/displays/<display_id>/photo` (without `.jpg`) serves the same image. Clients that can send
headers can use `Authorization: Bearer <token>` instead of the query string, which keeps the
token out of URLs and logs.

Treat the full URL as a password: anyone with it can fetch that display's photos.

## Validate the endpoint

Before configuring your display client, confirm the endpoint responds correctly. The route
answers `GET` only (a `HEAD` request such as `curl -I` returns `405`), so print the response
headers of a `GET`:

```bash
curl -s -D - -o /dev/null "https://<frameflow-host>/displays/kitchen/photo.jpg?token=<token>"
```

Expected response:

```
HTTP/2 200
content-type: image/jpeg
cache-control: no-store, max-age=0
x-photo-id: <content-hash>
```

Save the photo to disk to confirm it is the correct image:

```bash
curl -o /tmp/test.jpg "https://<frameflow-host>/displays/kitchen/photo.jpg?token=<token>"
open /tmp/test.jpg
```

Call the endpoint a second time. The `x-photo-id` header should change if there are multiple photos — the rotation is working.

## Configure DAKboard

### What DAKboard requires

DAKboard's [Photo URL block documentation](https://dakboard.freshdesk.com/support/solutions/articles/35000140022-add-a-single-photo-or-logo-to-dakboard)
says the block "only works with Secure Websites, HTTPS, with valid security certificates",
"cannot be used with locally hosted images", and that the URL must end in `.jpg`. A LAN
address such as `http://192.168.1.10:8000` does not work. Use the HTTPS tunnel hostname.

DAKboard has no documented way to send request headers, so the token goes in the URL.

### Photo URL block

In DAKboard, add a **Photo** block with a URL source and paste the display URL. Try these
forms in order and keep the first one that DAKboard accepts and renders:

1. `https://<frameflow-host>/displays/<display_id>/photo.jpg?token=<token>`
2. `https://<frameflow-host>/displays/<display_id>/photo.jpg?token=<token>&f=.jpg`
   (FrameFlow ignores `f`; it only makes the whole URL end in `.jpg`)

Form 1 was verified on DAKboard hardware on 2026-11-29 (see the
[checklist](#manual-validation-checklist)). If neither form works for you, a path-token form
needs an ADR-0011 amendment first.

DAKboard fetches the URL on each refresh cycle and displays the returned image.

### Refresh interval

The refresh interval controls how often DAKboard re-fetches the URL. This directly controls how often the photo changes.

FrameFlow serves a new photo on every request — there is no server-side timer. **The refresh interval is your rotation cadence.**

Recommended values:

| Use case | Interval |
|---|---|
| Active display (office, kitchen) | 5–15 minutes |
| Background frame (hallway, bedroom) | 30–60 minutes |
| Slow slideshow feel | 2–4 hours |

FrameFlow returns `Cache-Control: no-store, max-age=0` on this endpoint, so DAKboard will always fetch a fresh image regardless of browser-level caching.

### Changing a token

After rotating a display token (see [Security Operations](security.md#rotate-a-token)), edit
the DAKboard Photo block and paste the new URL. Until then the display gets `401`.

## Multi-display setup

Each display uses its own `display_id` and token. FrameFlow maintains an independent rotation history per display, so a photo shown on the kitchen display does not affect when the office display shows the same photo.

Example configuration for three displays:

| Display | display_id | URL |
|---|---|---|
| Kitchen | `kitchen` | `https://<frameflow-host>/displays/kitchen/photo.jpg?token=<kitchen token>` |
| Office | `office` | `https://<frameflow-host>/displays/office/photo.jpg?token=<office token>` |
| Grandma | `grandma-living-room` | `https://<frameflow-host>/displays/grandma-living-room/photo.jpg?token=<grandma token>` |

All three can be configured simultaneously. Each will cycle through the full photo library independently.

## Troubleshooting

### 401 — Missing or invalid token

```json
{"detail": "Missing or invalid token."}
```

The same response covers every case, so check each:

1. The token in the URL matches the one paired with this `display_id` in `FRAMEFLOW_DISPLAY_TOKENS`.
2. The `display_id` in the URL is listed there. A typo such as `kitcen` gets `401`.
3. FrameFlow was restarted after the setting changed.
4. You used the display token, not the admin token. The admin token does not work on display URLs.

FrameFlow logs each failure as `auth_failed: scope=display display_id=<id>`.

### 503 — No photos available

```json
{"detail": "No photos available."}
```

The photo library is empty or sync has not run. Trigger a sync with the admin token:

```bash
curl -X POST -H "Authorization: Bearer $FRAMEFLOW_ADMIN_TOKEN" https://<frameflow-host>/sync
```

Then check the photo count:

```bash
curl -H "Authorization: Bearer $FRAMEFLOW_ADMIN_TOKEN" https://<frameflow-host>/status
# {"status":"ok","photo_count":42,...}
```

### A photo is never shown

The display endpoint skips photos it cannot serve and shows the next one:

- **File missing on disk** (moved or deleted without a sync): the photo is marked unavailable. Run `POST /sync` to reconcile the database with the library.
- **File cannot be decoded** (for example a HEIC copied before it finished downloading): the photo is listed in `GET /status` under `display_failures`, with its `source_path` and error type, and is skipped until FrameFlow restarts. Replace the file; a repaired file gets a fresh attempt.

If no photo can be served, the endpoint returns 503 (above).

A display that asks again within `FRAMEFLOW_DISPLAY_REPEAT_SECONDS` (default `10`) gets the same photo again, as long as it is still available. DAKboard asks twice per refresh, so this keeps history to the photos the screen showed. The repeat is not recorded and makes no provider request. Set it to `0` to pick a new photo on every request.

### Display images and generated files

The endpoint always returns a JPEG generated from the original, with its longest edge at most `FRAMEFLOW_DISPLAY_MAX_EDGE` pixels (default `1920`) and EXIF orientation applied. Generated JPEGs are written under `FRAMEFLOW_GENERATED_PATH` (default `data/generated`), which must be outside the photo library; startup fails otherwise. Originals are never modified. Deleting the generated folder is safe: JPEGs are regenerated on the next request for each photo, at about 150 ms for a 12 MP HEIC on an Apple M-series Mac.

### 422 — Invalid display_id

```json
{"detail":[{"msg":"...","type":"string_pattern_mismatch",...}]}
```

The `display_id` contains characters that are not allowed (e.g. a space, slash, or special character). Only letters, digits, hyphens, and underscores are permitted. Check the URL in your display client configuration.

### Cannot reach the server

Symptoms: DAKboard shows a broken image or the curl command times out.

1. Confirm FrameFlow is running: `curl http://127.0.0.1:8000/health` from the server itself.
2. Confirm the tunnel or proxy is up: `curl https://<frameflow-host>/health` from another network.
3. Check that DAKboard uses the `https://` hostname, not a LAN address (DAKboard cannot load local images).

### Photos not changing

The display shows the same photo on every refresh.

1. Confirm there is more than one photo: `GET /status` (admin token) → `photo_count` should be > 1.
2. Confirm the cache header on the display endpoint (see [Validate the endpoint](#validate-the-endpoint)) → `cache-control: no-store, max-age=0`.
3. Check the DAKboard refresh interval — if it is set very long (e.g. 24 hours), photos will appear static.
4. Confirm the `display_id` in the URL matches what you expect. Two displays using the same `display_id` share a rotation history and advance it together.

## Manual validation checklist

The following steps require physical hardware and cannot be verified programmatically.

- [x] H1: DAKboard Photo block accepts and renders the token URL. Verified 2026-11-29: form 1 (`photo.jpg?token=<t>`) works
- [x] H2: Display requests come from the display's home IP (device fetch), not a cloud provider ASN (DAKboard server fetch). Verified 2026-11-29
- [x] H3: DAKboard does not send `HEAD` before `GET` (no `"HEAD /displays/... 405"` in the FrameFlow access log). Verified 2026-11-29
- [ ] A wrong token in the DAKboard URL shows a broken image, and FrameFlow logs `auth_failed`
- [ ] Image changes after the configured refresh interval elapses
- [ ] After N refresh cycles, photos rotate through the library without repetition before cycling back
- [ ] Multiple DAKboard panels configured with different `display_id` values show independent rotation sequences
- [ ] After stopping and restarting FrameFlow, rotation continues from where it left off (history is persisted in the database)
- [ ] If FrameFlow is unreachable, DAKboard shows its fallback behavior (broken image or last cached image — not a FrameFlow concern)
