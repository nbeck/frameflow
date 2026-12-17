# Admin Page Access

FrameFlow has an operator page at `https://<host>/admin`. It shows libraries, displays, sync
state and settings, and it can add and remove displays of an iCloud album library and show or
replace their URLs (see [Display URLs](#display-urls)). It never shows an admin token, an album
link or a key.

Two checks guard it (ADR-0015):

1. **Cloudflare Access** asks for a login before a request reaches the Mac.
2. **FrameFlow** checks the signed `Cf-Access-Jwt-Assertion` header on every `/admin` request:
   signature, issuer, audience, expiry, and that the email is on the allow list.

The page is off until all three FrameFlow settings below are set. While it is off, `/admin`
returns 404.

This page uses placeholders: `<host>` is your FrameFlow hostname, `<team>` your Zero Trust team
name, `<you@example.com>` your login email and `<aud-tag>` the application's AUD tag. Put the
real values only in Cloudflare, `~/.cloudflared/frameflow.yml` and `frameflow.env`.

## 1. Zero Trust organization

In the Cloudflare dashboard, open **Zero Trust** and create an organization on the Free plan.
Choose a team name. Your team domain is then `https://<team>.cloudflareaccess.com`.

Under **Zero Trust → Integrations → Identity providers**, check that a login method is
available. The built-in Cloudflare identity provider works as it is. The **One-time PIN**
method (a code sent by email) is optional.

## 2. Access application

Under **Zero Trust → Access controls → Applications**, add an application of type
**Self-hosted and private**:

- **Domain:** `<host>`, **path:** `admin`. Access covers `/admin` and everything under it.
- **Policy:** action **Allow**, Include → **Emails** → `<you@example.com>`.
- **Session duration:** 24 hours.

Save it, open its settings and copy the **Application Audience (AUD) tag**. That is `<aud-tag>`.

## 3. cloudflared

Access also lets cloudflared check the login before it forwards a request. Add a rule for the
admin paths to `~/.cloudflared/frameflow.yml`, **before** the `<host>` rule that already
exists:

```yaml
ingress:
  - hostname: <host>
    path: ^/admin(/|$)
    service: http://127.0.0.1:8000
    originRequest:
      access:
        required: true
        teamName: <team>
        audTag:
          - <aud-tag>
  - hostname: <host>
    service: http://127.0.0.1:8000
  - service: http_status:404
```

cloudflared uses the first rule that matches, so the order matters. The `path` rule is a
regular expression: it matches `/admin` and `/admin/...`, but not `/administrator`.

Only the admin rule carries `access`. `/displays/<id>/photo` and `/health` match the second
rule, so they work as before: DAKboard cannot log in to Access, and the display token stays
the only check on that path.

Check the file and restart the tunnel:

```bash
cloudflared tunnel --config ~/.cloudflared/frameflow.yml ingress validate
cloudflared tunnel --config ~/.cloudflared/frameflow.yml ingress rule https://<host>/admin
cloudflared tunnel --config ~/.cloudflared/frameflow.yml ingress rule https://<host>/health
```

The first `ingress rule` command must name rule 1, the second rule 2. Then restart cloudflared
the way you run it (see the [Deployment Guide](deploy-guide.md)).

## 4. WAF rule

If you use the WAF custom rule from
[Optional hardening](deploy-guide.md#optional-hardening), it must also let `/admin` and the
Access login paths through. The expression there already includes them.

## 5. FrameFlow settings

Add to `~/frameflow/frameflow.env`:

```bash
FRAMEFLOW_ACCESS_TEAM_DOMAIN=https://<team>.cloudflareaccess.com
FRAMEFLOW_ACCESS_AUD=<aud-tag>
FRAMEFLOW_ADMIN_EMAILS=<you@example.com>
TZ=America/Chicago
```

- `FRAMEFLOW_ADMIN_EMAILS` takes a comma-separated list. Case does not matter.
- `TZ` sets the zone the page shows times in. Without it, times are in UTC. Each time always
  carries its zone abbreviation (for example CST or UTC).

Restart the container:

```bash
cd ~/frameflow
docker compose up -d
docker compose logs frameflow | grep "admin page"
```

The log must show `admin page: on (1 allowed email)`. If it shows `admin page: off (...)`, the
reason in brackets names the setting to fix. A wrong admin setting turns the page off; it
never stops FrameFlow, so the displays keep working.

## 6. Checks

1. From outside, without a login, `/admin` must not return 200:

    ```bash
    curl -sI https://<host>/admin | head -1
    ```

    Expect a 302 to `<team>.cloudflareaccess.com`, or a 403 from Access.

2. On the Mac, a request without the Access header must get 403:

    ```bash
    curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/admin
    ```

3. In a browser, open `https://<host>/admin`, sign in, and check that the Overview page
   appears.
4. Run the `/health` and `/displays/<id>/photo` checks from the
   [Deployment Guide](deploy-guide.md). Both must still pass.

## Display URLs

Displays of an iCloud album library (the displays table) can be managed on the Displays page.
Displays in `FRAMEFLOW_DISPLAY_TOKENS` are listed but changed only in `frameflow.env`.

- **Add display** asks for a display ID and a library, then shows the new display URL.
- **Show URL** shows the stored URL again, with a Copy button. Each view logs one
  `admin_action:` line with your email and the display ID, never the token.
- **Make a new URL** replaces the token. The old URL stops working at once, so paste the new
  one into DAKboard. Displays added before schema version 10 have no stored URL; making a new
  URL stores one.
- **Remove display** asks you to type the display ID. Its URL stops working on the next
  request.

These need `FRAMEFLOW_LINK_KEY`; without it the page says so and changes nothing. Every action
is a form `POST`; a form left open across a restart says "This form expired" and changes
nothing.

**Where a URL starts.** Set the public address so shown URLs are right whatever address you
opened the page from:

```bash
FRAMEFLOW_PUBLIC_BASE_URL=https://<host>
```

It must be `https://` plus a host (and optional port), with no path. Unset, the page builds the
URL from its own address and says so under the URL. A malformed value is ignored, the Settings
page shows `invalid (ignored)`, and startup logs a WARNING naming the setting (never its value).
`frameflow admin display add` uses it too.

**Accepted risk.** Anyone with both the database (or a backup) and `FRAMEFLOW_LINK_KEY` can read
every display URL, as they can the album links. Keep backups of the database and the key apart
([Backup and Restore](backup-restore.md)).

## Add album

**Libraries → Add album** adds an iCloud album library and its first display in one step. It
asks for:

- **Library ID**: a-z, 0-9 and `-`, for example `smith-family`.
- **Name**: 1-100 printable characters.
- **Shared album link**: either form in [Link forms](reference-mode.md#link-forms). The field
  hides what you paste; the link is encrypted when saved and can never be shown again, not even
  after a refused form.
- **First display ID**: letters, numbers, `-` and `_`.

On success the page shows the new display URL, as **Add display** does. Photos appear after the
first sync. If the sync worker is not running, the page says what to do:
restart FrameFlow, or first set `FRAMEFLOW_REFERENCE_SYNC_ENABLED=true`.

The form is refused, and nothing is stored, when the cap in `FRAMEFLOW_MAX_REFERENCE_LIBRARIES`
is reached (the button is then disabled), when the library or display ID is already used, or
when the link is not a supported form. Each try logs one `admin_action: ... action=add_album`
line with the IDs, never the link.

## Library actions

Open a reference library under **Libraries**. The `default` library and local libraries have
no actions.

- **Replace link** takes a new link of the same form as the old one (a library keeps its
  provider; to change form, add a new library). Use it after the owner turned the link off and
  on, or upgraded the album. It resets the library's sync state so the next poll lists the
  album again. Displays and their URLs do not change. The field hides what you paste and is
  empty after a refused try.
- **Accept held sync** shows only while a sync is held (`degraded` / `anomaly`). It applies
  the held listing once, at the next scheduled poll. Read
  [A legacy album that went empty](reference-mode.md#a-legacy-album-that-went-empty) first.
- **Remove library** shows what it deletes (photos, history, cached images and displays) and
  asks you to type the library ID. Rows are removed in one transaction, then the cache
  folders. If a cache folder cannot be deleted, the Libraries page says so and the log has an
  `admin_cache_not_removed` warning naming the folder; delete it by hand.

Each try logs one `admin_action:` line (`replace_link`, `accept_sync` or `remove_library`)
with the library ID, never the link. The same actions remain in the CLI:
`frameflow admin library set-link`, `accept-sync` and `remove`.

## Turning it off

Remove any one of the three `FRAMEFLOW_` settings above and restart the container. `/admin`
then returns 404. You can leave the Access application and the cloudflared rule in place.

## Troubleshooting

A refused request logs one line, `admin_access_denied: reason=<reason> path=<path>`, and the
browser gets a plain 403. The log never contains the email or the token.

| Reason | Meaning |
|---|---|
| `missing_header` | No `Cf-Access-Jwt-Assertion` header. The request did not come through Access: check the cloudflared rule order, or it came from the Mac itself. |
| `bad_header` | The header is not a well-formed token. |
| `bad_token` | The token could not be read for another reason. |
| `unknown_kid` | The token's signing key is not in the team's current key set. Usually clears on its own after Cloudflare rotates keys. |
| `keys_unavailable` | FrameFlow could not fetch the team's keys from `https://<team>.cloudflareaccess.com/cdn-cgi/access/certs`. Check the team domain and outbound network access. |
| `bad_signature` | The token's signature does not match. |
| `expired` | The token has expired. Sign in again. |
| `not_yet_valid` | The token is not valid yet. Check the Mac's clock. |
| `bad_issuer` | The token is from another team. Check `FRAMEFLOW_ACCESS_TEAM_DOMAIN`. |
| `bad_audience` | The token is for another Access application. Check `FRAMEFLOW_ACCESS_AUD` against the application's AUD tag. |
| `missing_claim` | The token has no email or another required claim. |
| `email_not_allowed` | The login worked, but the email is not in `FRAMEFLOW_ADMIN_EMAILS`. |

If the log shows `admin page: TZ is not an IANA zone name; showing times in UTC`, fix the `TZ`
value (for example `America/Chicago`, not `CST`).
