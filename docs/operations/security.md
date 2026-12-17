# Security Operations

See `SECURITY.md` for vulnerability reporting. The design is recorded in ADR-0011
(`adr/0011-display-and-admin-tokens.md`).

## Security posture

FrameFlow requires tokens by default:

- an **admin token**, sent as an `Authorization: Bearer` header, for every admin route;
- a **display token** for each display, sent in the display URL (or as a Bearer header).

`GET /health` is always open, so Docker health checks and monitoring work without a token.
FastAPI's `/docs`, `/redoc` and `/openapi.json` are also open. They describe the API but return
no library data.

FrameFlow still does **not** provide user accounts, rate limiting or HTTPS termination. Put
HTTPS in front of it with Cloudflare Tunnel or a reverse proxy.

| Route | Credential |
|---|---|
| `GET /health` | none |
| `GET /displays/{display_id}/photo`, `GET /displays/{display_id}/photo.jpg` | that display's token: `?token=<t>` or `Authorization: Bearer <t>` |
| `POST /sync`, `GET /config`, `GET /status`, `GET /photos`, `GET /photos/{photo_id}/thumbnail`, `GET /photos/next` | admin token: `Authorization: Bearer <t>` only |

Tokens are scoped. A display token works only for its own `display_id` and never on admin
routes. The admin token does not work on display routes. On admin routes, a `?token=` query
parameter is ignored, so the admin token never ends up in a URL.

## Configure tokens

Generate each token separately:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(32))"
```

Set them in `.env`, or in the container environment:

```env
FRAMEFLOW_ADMIN_TOKEN=<admin token>
FRAMEFLOW_DISPLAY_TOKENS=kitchen=<kitchen token>,grandma=<grandma token>
```

Rules (startup fails with a configuration error otherwise; the error never prints a token):

- `FRAMEFLOW_DISPLAY_TOKENS` is a comma-separated list of `display_id=token` pairs.
- A `display_id` uses letters, digits, `-` and `_`, 1–64 characters, with no duplicates.
- Every token is at least 32 characters from `A-Z a-z 0-9 - _`. The command above produces 43.
- No token is used by two displays, and the admin token is not also a display token.

A display that is not listed gets `401`. Displays must be configured before use.

### Default: fail closed

| Configuration | Result |
|---|---|
| `FRAMEFLOW_ADMIN_TOKEN` set | Starts. Logs `auth=enabled displays=<count>`. With no display tokens, it logs a warning and every display request gets `401`. |
| No admin token | **Does not start**: `FRAMEFLOW_ADMIN_TOKEN is required (or set FRAMEFLOW_AUTH_DISABLED=true)`. |
| `FRAMEFLOW_AUTH_DISABLED=true` | Starts with every route open and logs a warning. Use it only for local development. |
| `FRAMEFLOW_AUTH_DISABLED=true` and any token set | **Does not start.** The configuration contradicts itself. |

The bind address does not change any of this. A FrameFlow bound to `127.0.0.1` behind
`cloudflared` is still reachable from the internet.

### Errors

Every authentication failure returns the same response:

```
HTTP/1.1 401 Unauthorized
www-authenticate: Bearer
cache-control: no-store

{"detail": "Missing or invalid token."}
```

That includes a missing token, a wrong token, another display's token, and an unknown
`display_id`, so the response does not reveal which display IDs exist. Tokens are compared in
constant time. Authentication runs before anything else, so a caller without a token never sees
`503`, `404` or `409`. Failures are logged at WARNING as `auth_failed: scope=...`, without the
token.

## Use the admin token

```bash
export FRAMEFLOW_ADMIN_TOKEN=<admin token>
curl -H "Authorization: Bearer $FRAMEFLOW_ADMIN_TOKEN" https://frameflow.example.com/status
curl -X POST -H "Authorization: Bearer $FRAMEFLOW_ADMIN_TOKEN" https://frameflow.example.com/sync
```

## Rotate a token

Settings are read only at startup.

1. Generate a new token (command above).
2. Replace it in `.env` or the container environment, then restart FrameFlow (for example,
   `docker compose up -d` or `docker restart frameflow`).
3. **Display token:** edit that display's DAKboard Photo URL block and paste the new URL
   (see [Display Client Setup](display-setup.md)). Until you do, that display gets `401` and
   shows a broken or last-cached image. Other displays are unaffected.
4. **Admin token:** update the scripts or shell profile that send it.

To revoke a display, remove its pair and restart.

Rotate a display token whenever its URL may have been exposed: a shared screenshot, a DAKboard
account someone else can see, or a log you do not control (below).

## Where tokens can leak

| Place | What FrameFlow does |
|---|---|
| uvicorn access log | uvicorn logs request paths with their query strings. FrameFlow redacts every `token=` value to `token=REDACTED` on the `uvicorn.access` logger. This covers the Docker image and `uv run frameflow`. |
| FrameFlow's own logs | Never contain tokens. The settings hold tokens as secret values, so `repr` and tracebacks do not show them. |
| A custom uvicorn `--log-config`, gunicorn, or another ASGI server | **Not covered.** The redaction is attached to `uvicorn.access` only. |
| Cloudflare (Security Events, analytics, Logpush) | **Not controllable.** Cloudflare records full request URLs, including display tokens. The admin token is header-only, and Cloudflare does not log `Authorization` by default. |
| nginx or Caddy access logs | **Not controllable.** The default formats include the query string. Use a log format without it, or turn access logging off for `/displays/`. |
| DAKboard | **Not controllable.** The token URL is stored in the DAKboard screen configuration and is visible to anyone with that DAKboard account. DAKboard does not document who fetches the image, but check H2 (verified 2026-11-29) showed that the display device fetches it from its home network, not DAKboard's servers ([manual validation checklist](display-setup.md#manual-validation-checklist)). |

Display tokens give read-only access to one display's rotation, so a leaked display token
exposes one display's photos until it is rotated.

## Reference libraries: link key and operator CLI

A reference library mirrors a shared album (ADR-0014). Its shared-album link is a bearer
secret: anyone holding it can see the album. FrameFlow stores only the link's token,
encrypted with AES-256-GCM under `FRAMEFLOW_LINK_KEY`, bound to the library ID. The link and
the key never appear in logs, `/status`, `/config` or command output.

Two link shapes are accepted. Neither comes from Apple documentation:

- `https://photos.icloud.com/shared/album/<token>` (**Unverified:** from spike code).
- `https://www.icloud.com/sharedalbum/#<token>`, the older "legacy" shape (**Verified** on
  one real album, 2026-12-15: the token is everything after the `#`, and may hold one `_`).

### Generate and store the key

```bash
KEY=$(python3 -c "import secrets,base64;print(base64.b64encode(secrets.token_bytes(32)).decode())")
echo "FRAMEFLOW_LINK_KEY=$KEY" >> ~/frameflow/frameflow.env
unset KEY
chmod 600 ~/frameflow/frameflow.env
docker compose up -d --force-recreate
```

**Back up the key with the database, but store the two apart.** A stolen database alone
reveals no links. A database without its key means re-entering every link with `set-link`.
Do not just change the key: every stored link would have to be entered again. Use
`frameflow admin key rotate` instead (see the [reference mode runbook](reference-mode.md#rotate-the-link-key)).

### Fail closed

With at least one reference library in the database, FrameFlow refuses to start when:

- `FRAMEFLOW_LINK_KEY` is unset or malformed;
- the key does not decrypt a stored link (wrong key, or a damaged row);
- a reference library has no stored link.

This affects every display, local ones included. With `restart: unless-stopped` the
container then restarts in a loop. `docker compose logs frameflow` names the reason and the
library, without any secret. A database with only the local library needs no key.

### Operator CLI

Links are read from a hidden prompt, or from stdin when it is not a terminal. Never pass a
link as an argument: arguments land in shell history and in `ps`. The CLI refuses anything
that looks like a link in its arguments.

```bash
docker compose exec frameflow frameflow admin library add smiths --name "Smiths"   # prompts for the link
docker compose exec frameflow frameflow admin library list
docker compose exec frameflow frameflow admin library set-link smiths              # replace the link
docker compose exec frameflow frameflow admin library accept-sync smiths           # apply a held sync once
docker compose exec frameflow frameflow admin library remove smiths                # asks you to type the ID
```

To pipe a link in (for example from a password manager), add `-T` so stdin is passed through
without a terminal: `pbpaste | docker compose exec -T frameflow frameflow admin library add smiths --name "Smiths"`.
`accept-sync` applies a held (anomaly) sync once, at the next poll; see
[Synchronization](../operations.md#reference-libraries-and-the-anomaly-guard). `remove` without a terminal needs `--yes`. It deletes the library's photos, history and
displays in one transaction, then its display cache. The `default` library cannot be added,
changed or removed. `FRAMEFLOW_MAX_REFERENCE_LIBRARIES` (default 10) caps how many reference
libraries exist. `library list` PHOTOS counts the photos a display can show, matching
`/status`; `remove` counts every stored row.

`library add` accepts a current link (`https://photos.icloud.com/shared/album/…`, provider
`ck`) and an older "legacy" link (`https://www.icloud.com/sharedalbum/#…`, provider `ss`). The
link parser is strict, and its errors are fixed text that never repeats what was typed:

- HTTPS only, on `photos.icloud.com`, `www.icloud.com` or `icloud.com`, with no port, user
  name or query.
- A legacy link must have the path `/sharedalbum/` and the whole album code after the `#`.
  A link with a language in the path, a `;` after the code, or a cut-off code is refused. A
  legacy-looking link with a bad code gets its own message, asking for the full link again.
- A link on the command line is refused before anything else runs, in either form: a link
  goes to the hidden prompt or stdin only.
- `set-link` refuses a link of the other form; a library keeps its provider.

For what differs for a legacy album (poll cost, revoke detection), see the
[reference mode runbook](reference-mode.md#legacy-shared-albums).

Displays of a reference library live in the displays table. It stores the SHA-256 of each
token, which is what requests are checked against, and the token encrypted under
`FRAMEFLOW_LINK_KEY` (AES-256-GCM, bound to the display ID), so the admin page can show the
display URL again. A ciphertext copied to another display ID does not decrypt. Displays of the
`default` library stay in `FRAMEFLOW_DISPLAY_TOKENS`; a display ID may be in one place only,
and startup fails if it is in both.

```bash
docker compose exec frameflow frameflow admin display add smiths-kitchen --library smiths   # prints the token once
docker compose exec frameflow frameflow admin display list                                 # ID, library, URL stored or not, created; never tokens
docker compose exec frameflow frameflow admin display remove smiths-kitchen                # asks you to type the ID
```

`display add` needs `FRAMEFLOW_LINK_KEY`; without it, it exits with code `3` before making a
token. It prints the token once, after the display is stored. It refuses an ID already used in
`FRAMEFLOW_DISPLAY_TOKENS` or the table, and `--library default`. Displays added before schema
version 10 have no stored URL (`list` shows `not stored`). `admin key rotate` re-encrypts
stored display URLs together with the album links. To rotate a token, use **Make a new URL** on
the [admin page](admin-access.md#display-urls), or `remove` the display and `add` it again, then
update the screen's URL. A removed token stops working on the next request. With
`FRAMEFLOW_PUBLIC_BASE_URL` set, `display add` prints the URL with that address instead of
`https://<your-host>`.

Exit codes: `0` success, `1` failure, `2` usage error, `3` configuration error (missing or
malformed key, missing or wrong-version database).

### Reference sync worker

The worker that polls reference libraries is off by default
(`FRAMEFLOW_REFERENCE_SYNC_ENABLED=false`); see
[Reference sync worker](../operations.md#reference-sync-worker) for turning it on and off.
It decrypts a library's link only for the poll that uses it, never keeps or logs it, and
redacts the token and any URL from error messages before logging them.

## Cloudflare Access (optional extra layer)

Cloudflare Access sits in front of the operator page only (ADR-0015). It does not replace
FrameFlow's tokens.

- **Admin page:** one Access application scoped to `<hostname>/admin`, with an identity policy
  (for example, your email address), plus a cloudflared rule for `/admin` and FrameFlow's own
  check of the Access JWT. See [Admin Page Access](admin-access.md).
- **Display path:** `/displays/` is never behind Access, so it needs no Bypass application.
  DAKboard cannot complete an Access login, and it has no documented way to send
  service-token headers. On that path, the FrameFlow display token is the only control.
- **Admin API routes** (`/sync`, `/status` and the others) keep FrameFlow's admin token. Run
  them on the Mac against `http://127.0.0.1:8000`, and block them on the public hostname with
  the WAF rule in [Optional hardening](deploy-guide.md#optional-hardening).

## Network binding

`FRAMEFLOW_HOST` (default `127.0.0.1`) controls where `uv run frameflow` listens. The Docker
image always listens on `0.0.0.0` inside the container; publish the port only where needed.

| Deployment | Binding |
|---|---|
| Cloudflare Tunnel (`cloudflared` on the same host) | `127.0.0.1`, or publish the container port on `127.0.0.1` only |
| Reverse proxy on the same host | `127.0.0.1` |
| Another device on the LAN calls FrameFlow directly | `0.0.0.0` or the server's LAN IP |

Tokens are required in every case.

> **Note:** `FRAMEFLOW_HOST` and `FRAMEFLOW_PORT` are read by `uv run frameflow`. They are
> ignored when you run `uvicorn` directly; pass `--host` and `--port` in that case.

## Reverse proxy examples

A reverse proxy adds TLS. FrameFlow still checks the tokens itself.

### nginx

```nginx
server {
    listen 443 ssl;
    server_name frameflow.example.com;

    ssl_certificate     /etc/ssl/certs/frameflow.crt;
    ssl_certificate_key /etc/ssl/private/frameflow.key;

    # Display URLs carry tokens in the query string: keep them out of the access log.
    location /displays/ {
        access_log off;
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    }
}
```

### Caddy

```caddyfile
frameflow.example.com {
    # Caddy does not write access logs unless a `log` directive is added. If you add one,
    # leave the query string out of it, because display URLs carry tokens.
    reverse_proxy 127.0.0.1:8000
}
```
