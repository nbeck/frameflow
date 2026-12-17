# ADR-0015: Operator Admin Page Behind Cloudflare Access

- Status: Accepted (issue #181)
- Date: 2026-12-16
- Amends: ADR-0014 ("Out of scope for v1", the rejected "admin HTTP API to add families",
  and hash-only storage for table displays)
- Amends: ADR-0011 (display and admin tokens: admin page sign-in and display token storage)

## Context

Everything an operator does today goes through the CLI inside the container
(`frameflow admin library ...`, `frameflow admin display ...`) or `curl` with the admin
bearer token on the Mac. That works, but:

- Setting up a family's DAKboard means running `display add` in a terminal on the Mac
  and copying the one-time token into a URL by hand.
- Library health (status, last sync, photo count, skipped items) is only visible as JSON
  from `/status`.
- Every setting is an environment variable. Changing one means editing `frameflow.env` and
  recreating the container.

Nate asked (2026-12-13) for an admin page, built over a few iterations, to manage settings
and albums and to get the URL a display pastes into DAKboard. He wants to reach it away
from home.

Two earlier decisions stand in the way:

- ADR-0014, "Out of scope for v1": "Per-family admin. No logins, no self-service, no
  family-facing UI."
- ADR-0014, alternatives: "An admin HTTP API to add families in v1" was rejected because it
  "would move link tokens over HTTP and need input validation, auth and audit for a job one
  operator does a few times a year."

This ADR revisits both for one operator. Family-facing access stays out of scope.

Facts that shape the design:

- The app cannot tell a local request from a tunnel request, because `cloudflared` connects
  from 127.0.0.1 (ADR-0011, "Context").
- A browser cannot attach the admin bearer token to page loads.
- Display tokens are stored only as SHA-256 (ADR-0014). The server cannot show an existing
  display URL again.
- Cloudflare Access puts an identity login in front of a tunnel hostname or path and sends
  the origin a signed JWT in `Cf-Access-Jwt-Assertion`. Cloudflare's docs say the origin
  should validate that token, and validate the header rather than the `CF_Authorization`
  cookie, "since the cookie is not guaranteed to be passed"
  ([Validate JWTs](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/)).
- `cloudflared` can require a valid Access JWT for an ingress rule before it proxies the
  request (`originRequest.access.required`,
  [Origin parameters](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/origin-parameters/)).

## Decision

### Audience and reach

- **One audience: the operator.** The admin page lives at `/admin` on the public tunnel
  hostname, so it is reachable from anywhere, including from the Mac itself through the same
  hostname.
- **Family access is out of scope.** It needs its own ADR (planned as AD5).

### Authentication: three independent layers

Each layer must hold on its own. A mistake in one must not open the page.

1. **Cloudflare Access application** on `<host>/admin` (and everything under it), with one
   Allow policy that lists the operator's email. Login method: the Cloudflare identity
   provider (Cloudflare account login with its MFA) or one-time PIN.
2. **`cloudflared` validates the Access JWT** for the `/admin` ingress rule
   (`access: required: true`, the team name and the application's AUD tag). Requests
   without a valid token never reach FrameFlow.
3. **FrameFlow validates the Access JWT** on every `/admin` request, as a router
   dependency:
   - It reads `Cf-Access-Jwt-Assertion` only. Not the cookie, and never an unverified email
     header.
   - The signature must be RS256 under a key from
     `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`. The key is chosen by `kid`.
     The key set is cached; an unknown `kid` triggers at most one refresh per minute. The
     certs URL comes from settings, never from the token.
   - `iss` must equal the configured team domain exactly. `aud` must contain the configured
     AUD tag. `exp` and `nbf` are checked with 60 seconds of clock skew.
   - The `email` claim must be in `FRAMEFLOW_ADMIN_EMAILS` (case-insensitive).
   - Every failure returns the same `403` with the same body, and logs the reason at INFO
     without the token.

The admin bearer token from ADR-0011 is unchanged. It keeps working for API routes with
`curl` on the Mac. It is never accepted on `/admin`, and the page never asks for it.

### Settings

| Setting | Meaning |
|---|---|
| `FRAMEFLOW_ACCESS_TEAM_DOMAIN` | `https://<team>.cloudflareaccess.com`. Must be HTTPS. |
| `FRAMEFLOW_ACCESS_AUD` | The Access application's AUD tag. Plain string; not a secret, but kept out of the public repo. |
| `FRAMEFLOW_ADMIN_EMAILS` | Comma-separated emails allowed on `/admin`. |

**Fail closed.** If any of the three is missing or invalid, every `/admin` route returns
`404`, startup logs one INFO line saying the admin page is off, and the rest of the app runs
as before. A malformed value (for example, an HTTP team domain) fails startup with a
`ConfigurationError` that names the setting.

- Amended 2026-12-16 in AD1 (#182): a missing or malformed setting turns `/admin` off
  (`404`), and startup logs one line naming the setting, never its value: INFO when it is
  missing, WARNING when it is malformed. Startup never fails because of these settings.

### Sessions and CSRF

- FrameFlow keeps no session. Access owns the login session. FrameFlow re-verifies the JWT
  on every request.
- Every state-changing request is a form `POST` with a CSRF token. The token is an HMAC of
  the JWT `sub` and a per-process random key, so it needs no storage and stops working after
  a restart (the page reloads and gets a new one). `GET` requests never change state.

### Response rules for `/admin`

- `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'`.
  No inline script or style. (`base-uri 'none'` amended 2026-12-16 in AD1, #182.)
- `X-Frame-Options: DENY`, `Cache-Control: no-store`, `Referrer-Policy: no-referrer`,
  `X-Content-Type-Options: nosniff`.
- HTML is rendered on the server from templates with autoescaping. No front-end framework
  and no build step. At most one small static JavaScript file (copy-to-clipboard).
- No secret is ever rendered except a display URL, and only in response to a POST that asks
  for it (below). Never an admin token, album link, link key, token digest or JWT.

### Display URLs: stored encrypted, viewable on the page

Decided by Nate on 2026-12-16, replacing his 2026-12-13 choice of "show once". This
amends ADR-0014's hash-only rule for table displays.

- **Storage.** `displays` gains `token_ciphertext` (nullable): the token encrypted with
  AES-256-GCM under `FRAMEFLOW_LINK_KEY`, the same scheme as album links, with
  `display:<display_id>` as associated data so a ciphertext cannot be moved to another
  display. Schema change: v9 to v10 (or the next free version if RM8 lands first), one new
  `_STEPS` step with the usual backup.
- **Auth is unchanged.** `token_sha256` stays and is still what `require_display_token`
  checks. Decryption happens only when the page shows a URL, never on the display path.
- **Viewing.** The display page shows the URL behind a "Show URL" button (a `POST` with a
  CSRF token), with Copy. The response has `Cache-Control: no-store`. Each view logs one
  INFO audit line (admin email, display ID), never the token.
- **Displays added before this change** have no ciphertext. Their page says "URL not
  stored. Make a new URL to store it." Making a new URL stores the new one.
- **Environment displays** (`FRAMEFLOW_DISPLAY_TOKENS`) are never stored or shown.
- **Make a new URL** still exists, for a leaked URL: new token, both columns replaced in one
  transaction, the old URL stops working at once.
- **Removing a display or a library** deletes the ciphertext with the row.
- **Key rotation** (`frameflow admin key rotate`, RM7) re-encrypts display ciphertexts along
  with links.
- **Accepted risk:** anyone with both the database (or a backup) and `FRAMEFLOW_LINK_KEY`
  can read every family's display URL. That is the same exposure the album links already
  have, and the album links are the more sensitive secret. Backups of the database and the
  key must stay apart, as `docs/operations/security.md` already says.
- Amended 2026-12-16 in AD2b (#183): an optional fourth setting, `FRAMEFLOW_PUBLIC_BASE_URL`
  (`https://<host>`, no path), is where a shown URL starts. When it is unset or malformed the
  page builds the URL from the request's `Host` header and says so under the URL; a malformed
  value logs one startup WARNING naming the setting, never its value. A failed CSRF check
  returns `403` with a "This form expired" page, distinct from the Access denial body.

### Album links

Decided by Nate on 2026-12-16: the page accepts album links. "Add album" is one flow:
paste the link (new `photos.icloud.com` or legacy `www.icloud.com/sharedalbum`), name the
library, and the page creates the library and its first display and shows the display URL.
The same field is used for "replace link".

- The link is sent once in a `POST` body, validated, encrypted with `FRAMEFLOW_LINK_KEY`
  exactly as the CLI does, and never echoed back, logged, or included in an error message.
  The form field is always empty in every response.
- **Accepted risk:** the link passes through Cloudflare's TLS termination. Cloudflare can
  see request bodies in transit, but does not log them by default. Display tokens already
  pass through Cloudflare in URLs.

### Settings on the page

Decided by Nate on 2026-12-16: read-only. Secrets show only "set" or "not set"; every other
setting shows its value and source. Nothing is editable, so there is no `settings` table and
no AD4. Photo change frequency is set in DAKboard.

### Environment displays

Displays in `FRAMEFLOW_DISPLAY_TOKENS` are shown read-only, marked "set in frameflow.env".
Since the 2026-12-16 cutover, the kitchen screen uses `kitchen-icloud` from the displays
table; the env `kitchen` entry is a rollback until the soak ends.

### Audit

Each state change logs one INFO line: admin email, action, library ID, display ID and
outcome. Never a token, link, JWT or cookie.

### Look and fonts

Decided by Nate on 2026-12-16: the page uses the Chalk design system (Nate's PFC design
system) unchanged. Its fonts are Apple-only, so FrameFlow adds a free fallback after each
one in its own font stacks:

| Chalk role | Chalk font | FrameFlow fallback |
|---|---|---|
| Titles | Avenir Next Bold | Figtree Bold |
| Sentences | Charter | Charis SIL |
| Controls and numbers | SF Pro Rounded (`ui-rounded`) | Nunito |

- All three fallbacks are SIL Open Font License.
- The woff2 files are served by FrameFlow from `/admin/static/fonts/`, in the image, never
  from Google Fonts, so `default-src 'self'` holds and the page makes no third-party calls.
- Apple devices keep the real Chalk fonts. Chrome on macOS has Avenir Next and Charter, but
  `ui-rounded` works only in Safari, so it shows Nunito for controls and numbers.

### Dependencies

Approved by Nate on 2026-12-16:

- **PyJWT** for JWT validation. It uses the `cryptography` package FrameFlow already has.
- **Jinja2** for templates with autoescaping (FastAPI's template support uses it).

### WAF rule

The documented WAF allowlist (`/health` and `/displays/` only) gains `/admin` and
`/cdn-cgi/access/`. The deploy guide's expression is updated to match.

### Changes to ADR-0014's and ADR-0011's text (applied on acceptance, 2026-12-16)

Pointers were added, matching how ADR-0014 records its changes to ADR-0011. Neither body was
otherwise rewritten:

- ADR-0014 status line: `Accepted. Operator admin page and table display token storage
  amended by ADR-0015.`
- ADR-0014, "Out of scope for v1", "Per-family admin": add "An operator-only admin page is
  allowed by ADR-0015. Family-facing access is still out of scope."
- ADR-0014, "Rejected alternatives", "An admin HTTP API to add families in v1": add
  "Revisited by ADR-0015 for an operator-only page behind Cloudflare Access."
- ADR-0014, "Impact on ADR-0011", "Admin stays one operator token in v1": add "The admin
  page uses Cloudflare Access identity instead (ADR-0015); the bearer token is unchanged for
  the API."
- ADR-0014, "Impact on ADR-0011", "Only the SHA-256 is stored": add "Amended by ADR-0015:
  table displays also store the token encrypted, for the admin page."
- ADR-0011 status line: `Accepted (issue #105). Token storage for reference-library displays
  amended by ADR-0014 and ADR-0015. Admin page sign-in amended by ADR-0015.`
- ADR-0011, after the paragraph that starts "Amended by ADR-0014": add "Amended by
  ADR-0015: table displays also store the token encrypted, for the admin page.
  `require_display_token` still checks only the SHA-256."
- ADR-0011, "Cloudflare Access (optional extra layer)": add "Amended by ADR-0015: the
  operator admin page at `/admin` requires Cloudflare Access, and FrameFlow validates the
  Access JWT itself. The admin bearer token is unchanged for the API."
- `adr/README.md`: list ADR-0015, mark ADR-0014 "Accepted; amended by ADR-0015" and ADR-0011
  "Accepted; amended by ADR-0014 and ADR-0015".

## Consequences

- Easier: set up a family's DAKboard, and check library health from a browser away from home,
  without a terminal on the Mac.
- Harder: FrameFlow now depends on Cloudflare Access for the admin page. If Cloudflare or
  the tunnel is down, the page is unreachable; the CLI still works on the Mac.
- New operator setup: a Zero Trust organization, an Access application, the AUD tag, a WAF
  rule change and a `cloudflared` ingress rule. The deploy guide documents each step.
- New attack surface on the internet, guarded by three layers. A test suite signs JWTs with
  a local key; CI never calls Cloudflare.
- Two new dependencies: Jinja2 and PyJWT (approved 2026-12-16).
- Deferred: family access (AD5, own ADR), a grace window for a newly made display URL.
- Ruled out for now: editable settings (Nate, 2026-12-16).

## Rejected alternatives

- **Local-only page on 127.0.0.1 with an admin-token login form.** Simplest, and no
  Cloudflare setup. Rejected by Nate (2026-12-13) because he wants the page away from home.
- **App-native logins (passwords, sessions, resets).** The largest and riskiest code in the
  plan, for a public repo with one maintainer. Access does it at the edge.
- **Trusting Cloudflare Access alone, with no JWT check in FrameFlow.** One dashboard
  mistake (a policy edit, a path typo, the WAF rule removed) would open the page.
  Cloudflare's docs say to validate the token at the origin.
- **Admin bearer token in a cookie or URL.** Puts the API's master credential in the browser
  or in logs.
- **Show once, hash only** (Nate's 2026-12-13 choice, replaced 2026-12-16). Safer, but a
  lost URL meant re-pasting into DAKboard, and Nate wants to look URLs up on the page.
- **Keep URLs in a password manager instead.** No change to FrameFlow, but URLs live outside
  the page Nate manages displays from.
- **Rotation with an overlap window.** No blank frame during a switch, but two live tokens
  per display and a schema change, for a rare event.
