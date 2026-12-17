# ADR-0011: Display and Admin Tokens

- Status: Accepted (issue #105). Token storage for reference-library displays amended
  by ADR-0014 and ADR-0015. Admin page sign-in amended by ADR-0015.
- Date: 2026-11-29
- Amends: ADR-0010 (the "Security posture" section and the thumbnail `Cache-Control` value)

## Context

ADR-0010 assumed a trusted home LAN and deferred authentication. That assumption no longer
holds. Displays are planned for relatives' homes, reached through Cloudflare Tunnel, so every
route is reachable from the internet. Today anyone with the hostname can:

- trigger `POST /sync`,
- read the library path from `/config` and `/status`,
- list every source path from `/photos`,
- pull photos for any `display_id` from `/displays/{display_id}/photo`, or originals from
  `/photos/next` and `/photos/{id}/thumbnail`.

Binding to `127.0.0.1` no longer means "private". `cloudflared` running on the same host
connects to `127.0.0.1:8000`, so a localhost-bound FrameFlow behind a tunnel is still on the
internet. The Docker image ignores `FRAMEFLOW_HOST` entirely: its `CMD` runs uvicorn with
`--host 0.0.0.0`.

### What DAKboard can do (findings)

| Question | Finding | Source |
|---|---|---|
| Can the Photo URL block send custom headers or authentication? | **Not documented.** The URL block article has no header, credential, or auth field. Integrations that need auth (Immich, Google Photos) have their own blocks with an API-key field or OAuth. A user on the Plex forum reports "no authentication options" in the URL setting (anecdotal). | [Add a single photo or logo](https://dakboard.freshdesk.com/support/solutions/articles/35000140022-add-a-single-photo-or-logo-to-dakboard), [Immich block](https://dakboard.freshdesk.com/support/solutions/articles/35000308011), [Plex forum](https://forums.plex.tv/t/photo-library-address/732228) |
| HTTPS or LAN? | Documented: "The Photo URL block only works with Secure Websites, HTTPS, with valid security certificates." and "This cannot be used with locally hosted images." | [Add a single photo or logo](https://dakboard.freshdesk.com/support/solutions/articles/35000140022-add-a-single-photo-or-logo-to-dakboard) |
| URL shape | Documented: "add .jpg to the end of the pasted URL. This is required!" Nothing about query strings. | same |
| Does DAKboard fetch from its cloud or from the device? | **Not documented.** "Cannot be used with locally hosted images" together with the HTTPS requirement suggests either a cloud-side fetch or the device's browser blocking mixed content, but neither is stated. | none |

Consequences of these findings:

1. **The display token must go in the URL.** Nothing documents a way to send a header.
2. **Display URLs must be HTTPS on a public hostname**, which in practice means the tunnel. The
   current `display-setup.md` examples (`http://192.168.1.10:8000/...`) contradict DAKboard's
   own docs and are replaced.
3. **The URL should end in `.jpg`.** FrameFlow adds a `/displays/{display_id}/photo.jpg` route.
   Whether DAKboard accepts `photo.jpg?token=...` (that is, whether its `.jpg` check is a plain
   suffix check on the whole URL) is not documented.

**Verify on hardware (Nate):**

- **H1.** A DAKboard Photo URL block accepts and renders a token URL. Try the forms in
  "Token placement" in order:
  1. `https://<tunnel-host>/displays/<id>/photo.jpg?token=<token>`
  2. `https://<tunnel-host>/displays/<id>/photo.jpg?token=<token>&f=.jpg`, so the whole URL
     ends in `.jpg`.

  Record which form works. If neither works, use the path-token fallback, which needs an
  amendment to this ADR before it ships.
- **H2.** Where the fetch comes from. In the Cloudflare dashboard (Security → Events, or
  Analytics filtered to the display path), check the source IP and ASN of the display
  requests. A residential IP matching the display's home network means the device fetches the
  image. A cloud provider ASN means DAKboard's servers fetch it. This does not change the
  design, but it does change who holds the token (see "Leaks").
- **H3.** Whether DAKboard sends `HEAD` before `GET`. FastAPI `GET` routes answer `HEAD` with
  405, so a client that requires a successful `HEAD` would fail. Check FrameFlow's access log
  (`"HEAD /displays/... 405"`) or Cloudflare's request log. If DAKboard does send `HEAD`,
  supporting it is an amendment to this ADR, not a silent fix.

## Decision

### Token placement

- **Display routes** (`GET /displays/{display_id}/photo` and the new alias
  `GET /displays/{display_id}/photo.jpg`) accept a display token in either:
  - the `token` query parameter (for DAKboard and other clients that cannot send headers), or
  - an `Authorization: Bearer <token>` header (preferred for clients that can send it, such as
    kiosk scripts and tablets, because the token then stays out of URLs).
- **Admin routes** accept the admin token **only** as `Authorization: Bearer <token>`. A
  `?token=` value is ignored on admin routes, so the admin token never ends up in URLs or
  access logs.
- **Tokens are scoped.** A display token works only for its own `display_id` and never on
  admin routes. The admin token does not work on display routes, so it never needs to be
  pasted into DAKboard.
- **URL forms for DAKboard, tried in this order (H1):**
  1. `/displays/{display_id}/photo.jpg?token=<t>`
  2. `/displays/{display_id}/photo.jpg?token=<t>&f=.jpg`. FrameFlow ignores unknown query
     parameters, so `f` only makes the URL end in `.jpg`. No code supports it specifically;
     a test pins the behavior.
  3. Fallback, only if both fail: a path form `/displays/{display_id}/{token}/photo.jpg`. Not
     built now, and it needs an amendment to this ADR.

### Configuration (settings-first, per ADR-0010)

| Setting | Type | Meaning |
|---|---|---|
| `FRAMEFLOW_ADMIN_TOKEN` | secret string | Admin bearer token. Empty counts as unset. |
| `FRAMEFLOW_DISPLAY_TOKENS` | secret string | Comma-separated `display_id=token` pairs, for example `kitchen=AbC...,grandma=XyZ...`. Whitespace around items is trimmed. Empty means no displays. |
| `FRAMEFLOW_AUTH_DISABLED` | bool, default `false` | Explicit opt-out that runs with no authentication (see "Default behavior"). |

Both token settings are pydantic `SecretStr`, so `repr(settings)` and tracebacks never show
them. `FRAMEFLOW_DISPLAY_TOKENS` is read as a plain secret string and parsed in
`validate_settings()`, not by a pydantic validator. A pydantic `ValidationError` includes
`input_value` in its message, which would print the tokens at startup. A plain string cannot
fail type validation, so the only parser is ours, and its errors name the `display_id` and
never the token.

Validation rules (startup fails with `ConfigurationError`):

- Each `display_id` matches the existing display path pattern `^[a-zA-Z0-9_-]{1,64}$`.
- Each token, admin included, matches `^[A-Za-z0-9_-]{32,}$`. That is at least 32 URL-safe
  characters (192 bits or more if generated randomly). URL-safe characters need no encoding in
  a query string, and they cannot contain `,` or `=`, so the pair format stays unambiguous.
- No `display_id` appears twice, no token is shared between displays, and the admin token is
  not also a display token.

Generate a token:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
# 43 characters, 256 bits
```

No `displays` table and no hashed storage. The secrets already live in plain text in `.env`
or in the container environment, so hashing them in memory adds nothing at this scale. A
database-backed token store is deferred until tokens must change at runtime.

Amended by ADR-0014: displays for reference libraries are stored in a `displays` table that
holds only each token's SHA-256 and the display's library. The operator CLI adds them at
runtime. `FRAMEFLOW_DISPLAY_TOKENS` still configures displays for the `default` library.

Amended by ADR-0015: table displays also store the token encrypted, for the admin page.
`require_display_token` still checks only the SHA-256.

### Comparison

- `hmac.compare_digest` on the SHA-256 digests of the presented and expected tokens. Digests
  have a fixed length, so the comparison time depends on neither the token contents nor the
  token length.
- For an unknown `display_id`, the check still runs against a fixed dummy value and then
  fails. A wrong token, a missing token, an unknown `display_id`, and another display's token
  all take the same code path and return the same response.

### Unknown display IDs

When auth is enabled, a `display_id` that has no configured token is rejected with the same
401 as a wrong token. A display therefore no longer "becomes known on its first request", as
ADR-0010 put it. It must be configured first. Rotation history is still keyed by
`display_id`, with no schema change.

### Admin token scope

The admin token is required for: `POST /sync`, `GET /config`, `GET /status`, `GET /photos`,
`GET /photos/{photo_id}/thumbnail`, and `GET /photos/next`.

Open routes: `GET /health` (Docker `HEALTHCHECK`, monitoring), plus FastAPI's `/docs`,
`/redoc`, and `/openapi.json`. Those three describe the API shape, which is public in the repo
anyway, and return no library data. Hiding them is out of scope.

### `/photos/next` (legacy)

**Keep it, behind the admin token, and mark it `deprecated=True` in OpenAPI.** It serves
originals (full size, original filename in `Content-Disposition`), not display JPEGs, so it is
the wrong endpoint for an internet-facing display credential. It is part of the v1.0 contract,
so it is not removed in this change. Removal is a separate, later decision.

### Thumbnail caching (amends ADR-0010)

`/photos/{photo_id}/thumbnail` changes from `public, max-age=86400, immutable` to
`private, max-age=86400, immutable`. Now that the route needs a token, `public` would let a
shared cache, such as a Cloudflare cache rule, store the thumbnail and serve it to callers
without a token.

### Default behavior

**Recommendation: fail closed, with an explicit opt-out.**

| Configuration | Result |
|---|---|
| Auth on (default) and `FRAMEFLOW_ADMIN_TOKEN` set | Starts. Display routes accept only configured display tokens. If `FRAMEFLOW_DISPLAY_TOKENS` is empty, it logs a WARNING that every display request will get 401. |
| Auth on (default) and no admin token | **Startup fails** with `ConfigurationError: FRAMEFLOW_ADMIN_TOKEN is required (or set FRAMEFLOW_AUTH_DISABLED=true)`. |
| `FRAMEFLOW_AUTH_DISABLED=true` and no tokens | Starts with today's behavior, all routes open. Logs a WARNING at every startup. |
| `FRAMEFLOW_AUTH_DISABLED=true` and any token set | **Startup fails.** The configuration contradicts itself, and a silent choice either way is unsafe. |

Alternatives weighed:

- **Fail only when bound to a non-localhost address:** rejected. FrameFlow does not reliably
  know its bind address. The Docker `CMD` and direct `uvicorn` runs bypass `FRAMEFLOW_HOST`.
  And localhost is not private behind `cloudflared` (see Context), which is the main
  deployment this issue exists for.
- **Warn only:** rejected. A warning in a container log protects nothing, and the forgotten
  case is exactly the dangerous one.
- **Explicit `FRAMEFLOW_AUTH_DISABLED=true` (chosen):** safe by default whatever the bind
  address or runtime. Local development and tests opt out in one visible line.

This is a breaking change for existing deployments, including Nate's own, which must add an
admin token (and display tokens) or opt out. The CHANGELOG records it under "Breaking".

The Docker `CMD` stays as it is (binding `0.0.0.0`). Fail-closed covers it. The smoke test
passes tokens (see the implementation plan).

### Errors

| Condition | Status | Body | Headers |
|---|---|---|---|
| Token missing, wrong, for another display, an admin token on a display route, a display token on an admin route, or an unknown `display_id` | **401** | `{"detail": "Missing or invalid token."}` (the standard FastAPI shape already used elsewhere) | `WWW-Authenticate: Bearer`, `Cache-Control: no-store` |

- **401, not 403:** every failure is "no valid credential for this resource". FrameFlow has no
  roles where a valid identity is refused, so 403 has no case to cover.
- **Not 404:** 404 for an unknown `display_id` would make it look like a broken URL and would
  hint at which IDs exist.
- **Order:** authentication runs before route logic, so an unauthenticated caller never sees
  503 (empty library), 409 (sync running), or 404 (photo id). A `display_id` that fails the
  path pattern still gets 422. That pattern is public, so this reveals nothing.
- **No echo:** the `token` query parameter is declared as a plain optional string with no
  pattern. A FastAPI 422 body includes the rejected `input`, and that would echo a token back.
- **No enumeration:** the body, headers, and code path are identical for an unknown ID and a
  known ID with a wrong token (see "Comparison"). Display IDs are not treated as secrets after
  this change. Only the token is.
- Failed attempts are logged at WARNING as
  `auth_failed: scope=display display_id=%s client_ip=%s` or `auth_failed: scope=admin path=%s`,
  never with the token.

### Leaks

| Where | Risk | FrameFlow's control |
|---|---|---|
| uvicorn access log | **Verified leak.** uvicorn 0.55 (`protocols/utils.py`, `get_path_with_query_string`, used by both the `httptools` and `h11` protocols) logs `"GET /displays/k/photo.jpg?token=... HTTP/1.1" 200`. | **Controlled.** `configure_logging()` attaches a `logging.Filter` to the `uvicorn.access` logger that rewrites the path argument, replacing the value of any `token` query parameter with `REDACTED`. uvicorn configures its loggers before it imports the app, so the filter is attached after uvicorn's setup and stays attached. Covered by tests and by the Docker smoke test. |
| FrameFlow's own logs | Low. No route logs request URLs or headers. | **Controlled.** Auth logs carry no token. The startup line logs `auth=enabled displays=<count>`, never values. `SecretStr` keeps tokens out of `repr`. A test checks that no token appears in any captured log. |
| Custom `--log-config`, gunicorn, or another ASGI server | A different access logger. | **Not controlled.** Documented: the redaction covers uvicorn's `uvicorn.access` logger only. |
| Cloudflare (edge logs, Security Events, Logpush, analytics) | Records full request URIs, query string included. | **Not controlled.** Documented. Mitigations: display tokens are read-only and per display; rotate one if it is exposed; the admin token is header-only, and Cloudflare does not log `Authorization` by default. |
| Reverse proxies (nginx, Caddy) | Default access log formats include the query string. | **Not controlled.** Documented, with a pointer to the proxy's log format settings. |
| DAKboard account and config | The token URL is stored in DAKboard's screen config and is visible to anyone with access to that DAKboard account. If DAKboard fetches from its cloud (H2), DAKboard's servers also see the URL. | **Not controlled.** Documented. One token per display limits the blast radius. |
| Browser history and Referer | A device browser fetching the image could keep the URL. The image request itself sends no token-bearing `Referer` onward. | **Not controlled.** Low risk. |

### Cloudflare Access (optional extra layer)

Cloudflare Access is documented as defence in depth, not as a substitute for FrameFlow's
tokens.

Amended by ADR-0015: the operator admin page at `/admin` requires Cloudflare Access, and
FrameFlow validates the Access JWT itself. The admin bearer token is unchanged for the API.

- **Admin paths:** an Access application on the FrameFlow hostname with an identity-provider
  policy (for example, Nate's email) puts a login in front of `/sync`, `/status`, and the
  other admin routes. Scripts that call admin routes need an Access service token instead,
  sending the `CF-Access-Client-Id` and `CF-Access-Client-Secret` headers, with the policy
  action set to **Service Auth**
  ([service tokens](https://developers.cloudflare.com/cloudflare-one/identity/service-tokens/)).
- **Display path:** DAKboard cannot pass Access. It cannot complete an IdP login, and a service
  token needs custom headers, which DAKboard has no documented way to send. The service-token
  docs describe headers only, with no query-string form. So the display path needs a
  path-scoped Access application (`<host>/displays/`) with a **Bypass** policy. Cloudflare
  says Bypass "does not enforce any Access security controls and requests are not logged"
  ([policies](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/)).
  On that path, FrameFlow's display token is the only control.
- A community report says a path-scoped Bypass stopped applying after a month
  ([forum](https://community.cloudflare.com/t/cloudflare-access-exclude-path-from-authentication/204893)).
  This is anecdotal. If it happens, the display shows a broken image rather than exposing
  anything, which is fail-safe.
- **Update 2026-12-16:** superseded by [ADR-0015](0015-operator-admin-page.md). The Access
  application is scoped to `/admin` only, so there is no `/displays/` Bypass application.

### Token rotation

1. Generate a new token (`secrets.token_urlsafe(32)`).
2. Replace it in `.env` (or the container environment) and restart FrameFlow
   (`docker compose up -d` or `docker restart frameflow`). Settings are read only at startup.
3. **Display token:** edit that display's DAKboard Photo URL block and paste the new
   `...photo.jpg?token=<new>` URL. Between the restart and the DAKboard edit, that display gets
   401 and shows a broken or last-cached image. Other displays are unaffected.
4. **Admin token:** update whatever scripts or shell aliases send it.
5. Revoking a display means removing its pair and restarting. Its URL then gets 401.

There is no overlap window (two valid tokens per display). That is deferred, because a short
gap on one display is acceptable at home scale.

## Consequences

- Every route except `/health` (and the API docs) needs a token. That breaks existing
  deployments until they configure tokens or opt out explicitly.
- Display IDs must be configured before use. Typo IDs now get 401 instead of silently starting
  a new rotation history.
- DAKboard URLs carry a long-lived secret, and some logs FrameFlow cannot control (Cloudflare,
  proxies, DAKboard) will hold it. Display tokens are scoped to read-only display delivery for
  one display, and they are rotated by editing settings and restarting.
- ADR-0010's "UUID display ID as obscurity" guidance is retired. Friendly IDs are fine now.
- Deferred: overlap rotation, hashed or database-backed tokens for
  `FRAMEFLOW_DISPLAY_TOKENS` displays (reference-library displays use the hashed table from
  ADR-0014), rate limiting or lockout
  (impractical to brute-force 192+ bits; Cloudflare rate limiting can be added at the edge),
  hiding `/docs`, real client IPs behind the tunnel (`CF-Connecting-IP`), and removing
  `/photos/next`.
- H1, H2 and H3 are verified on hardware before #105 is closed.
