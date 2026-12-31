# Deployment Guide

A start-to-finish deployment of FrameFlow v1.2.0 for a DAKboard display: Docker on a Mac mini
(through OrbStack), reached from the internet through a named Cloudflare Tunnel. Linux hosts
(Raspberry Pi, mini PC) get short notes where a step differs.

Throughout, the public hostname is written `frame.<your-domain>`. The worked example is
`frame.nathanbeck.app`. Replace it with your own.

Steps marked **Unverified** have not been checked against official documentation or run on
this setup. Check them when you follow the guide, and update this page with what you find.

## What you'll end up with

FrameFlow runs in one Docker container on the Mac mini, with the photo folder mounted
read-only and its database in a Docker volume. The container listens on `127.0.0.1:8000`
only, so nothing on your LAN or the internet can reach it directly. A `cloudflared` process
on the same Mac keeps an outbound connection to Cloudflare, which serves
`https://frame.<your-domain>` and forwards each request through that connection. DAKboard
fetches one photo per refresh from that HTTPS URL, with the display's token in the query
string.

```
DAKboard device
   │  GET https://frame.<your-domain>/displays/<id>/photo.jpg?token=<t>
   ▼
Cloudflare (DNS, TLS)
   │  named tunnel "frameflow" (outbound connection from the Mac)
   ▼
cloudflared on the Mac mini  →  http://127.0.0.1:8000
   ▼
FrameFlow container (frameflow:1.2.0)
   ├── /photos    ← your photo folder, read-only
   └── /app/data  ← named volume frameflow-data (database, display JPEGs)
```

## Prerequisites

- **macOS 14 (Sonoma) or later.** OrbStack "Supports macOS 14.0+"
  ([download page](https://orbstack.dev/download), [FAQ](https://docs.orbstack.dev/faq)).
- **A Cloudflare account with your domain on Cloudflare DNS** (the domain's nameservers point
  at Cloudflare). A named tunnel routes a hostname in a zone on your account.
- **Git and Homebrew** on the Mac, and a clone of this repository.
- **A photo folder.** This guide uses `~/frameflow/photos`. Avoid folders macOS protects
  (Desktop, Documents, Pictures, the Photos library).
  **Unverified:** whether OrbStack needs extra macOS privacy permission to read those folders;
  OrbStack's docs do not say.
- **About 2 GB of free disk** for OrbStack, the build cache and the image, plus room for the
  generated display JPEGs (one per photo, at most 1920 pixels on the longest edge).
  **Unverified:** the 2 GB figure. OrbStack publishes no minimum; its disk image "only takes
  as much space as you use" ([FAQ](https://docs.orbstack.dev/faq)).

## Keep the Mac available

The display can only fetch photos while the Mac is awake, OrbStack is running, and the
tunnel is up. OrbStack is a user-level app: it starts when a user logs in, and its
maintainers say running it as a boot-time daemon is not supported
([orbstack#1444](https://github.com/orbstack/orbstack/issues/1444),
[orbstack#1767](https://github.com/orbstack/orbstack/issues/1767)). So the Mac must log in by
itself after a restart.

1. **Prevent sleep.** System Settings → **Energy** → turn on
   **Prevent automatic sleeping when the display is off**
   ([Apple: Change Energy settings](https://support.apple.com/guide/mac-help/change-energy-settings-mchlp1168/mac)).
2. **Start after a power failure.** In the same pane, turn on
   **Start up automatically after a power failure** (newer macOS: **Start up when power is
   connected** → **After power failure**). Optionally turn on **Wake for network access**.
3. **Log in automatically.** System Settings → **Users & Groups** → **Automatically log in
   as** → your account ([Apple: log in automatically](https://support.apple.com/en-us/102316)).
   The menu is dimmed while FileVault is on: Apple lists "FileVault is turned on" as a reason
   manual login is required. Choose one:
    - turn FileVault off on this Mac (weigh that against what else is stored on it), or
    - keep FileVault and unlock the Mac yourself after every restart (at the keyboard, or
      over SSH with Remote Login on, which Apple supports on Apple silicon with macOS 26 or
      later: [Intro to FileVault](https://support.apple.com/guide/deployment/intro-to-filevault-dep82064ec40/web)).

   With FileVault on, the display stays down after **every** restart (a power loss or a
   macOS update) until someone unlocks the Mac and logs in.

   > **Unverified:** it has not been verified whether an SSH FileVault unlock leaves a
   > logged-in GUI session. Apple's FileVault pages do not say what state the Mac is in
   > after the unlock. If it stops at the login window, OrbStack and the
   > `app.frameflow.tunnel` launch agent do not start until someone logs in at the Mac (or
   > through Screen Sharing). Test it once: restart, unlock over SSH, and check whether
   > `https://frame.<your-domain>/health` answers before anyone logs in.

The same power settings from Terminal (`man pmset`):

```bash
sudo pmset -a sleep 0          # never sleep the system
sudo pmset -a autorestart 1    # restart after power loss
sudo pmset -a womp 1           # optional: "Wake for network access"
pmset -g                       # show the settings in use
```

Automatic login has no `pmset` equivalent; set it in System Settings.

**If you skip this step:** after a power cut or a macOS update restart, the Mac sits at the
login window (or the FileVault unlock screen). OrbStack does not start, so the container does
not run, and the tunnel's launchd agent (below) does not run either. DAKboard shows a broken
or last-cached image until someone logs in. If the Mac just sleeps, the same happens until it
wakes.

> **Linux:** no login is needed. Docker Engine runs as a systemd service, and the
> `restart: unless-stopped` policy brings the container back at boot. Enable the service with
> `sudo systemctl enable docker`.

## Install OrbStack

```bash
brew install --cask orbstack
```

OrbStack's docs print `brew install orbstack`
([Headless](https://docs.orbstack.dev/headless), [Quick start](https://docs.orbstack.dev/quick-start));
OrbStack is a cask, so both forms install the same app. Open OrbStack once to finish setup,
then turn on **Start at login** in its settings, or from Terminal:

```bash
orb config set app.start_at_login true
```

(The command comes from OrbStack's maintainer in
[orbstack#1581](https://github.com/orbstack/orbstack/issues/1581).
**Unverified:** where the switch sits in the OrbStack Settings window; the
[settings docs](https://docs.orbstack.dev/settings) do not list it.)

Check that the Docker engine and Compose answer:

```bash
docker version
docker compose version
```

`docker version` must print both a **Client** and a **Server** section. OrbStack includes
the Docker engine and Compose ([OrbStack Docker docs](https://docs.orbstack.dev/docker/)).

> **Linux:** install Docker Engine and the Compose plugin from
> [docs.docker.com/engine/install](https://docs.docker.com/engine/install/). The image is
> built for linux/amd64 and linux/arm64, so a Raspberry Pi 4 or 5 on a 64-bit OS works.

## Build the image

```bash
cd ~/dev/frameflow            # your clone
git fetch --tags
git checkout v1.2.0
docker build -t frameflow:1.2.0 .
```

No FrameFlow image is published to a registry. The image bundles `pillow-heif`, whose native
libraries are GPL-2.0-or-later (`libx265`) and LGPL-3.0, and GPL obligations attach when an
image is distributed. Building and running it on your own hardware does not distribute it.
See [Third-party licensing](deployment.md#third-party-licensing).

## Configuration file

All settings use the `FRAMEFLOW_` prefix (see [Configuration](../operations.md#configuration)).
Create `~/frameflow/frameflow.env`, readable only by you. The `$(...)` substitutions run
inside the heredoc, so the generated tokens are written to the file and never appear in your
shell history or on screen:

```bash
mkdir -p ~/frameflow/photos
( umask 077
  cat > ~/frameflow/frameflow.env <<EOF
FRAMEFLOW_ENVIRONMENT=production
FRAMEFLOW_PHOTO_LIBRARY=/photos
FRAMEFLOW_ADMIN_TOKEN=$(openssl rand -hex 32)
FRAMEFLOW_DISPLAY_TOKENS=kitchen=$(openssl rand -hex 32)
FRAMEFLOW_SYNC_ENABLED=true
FRAMEFLOW_SYNC_INTERVAL_SECONDS=300
FRAMEFLOW_LOG_LEVEL=INFO
EOF
)
chmod 600 ~/frameflow/frameflow.env
ls -l ~/frameflow/frameflow.env     # -rw-------
```

| Setting | Value here | Default | Notes |
|---|---|---|---|
| `FRAMEFLOW_PHOTO_LIBRARY` | `/photos` | `photos` | The mount point inside the container. Must exist at startup. |
| `FRAMEFLOW_ADMIN_TOKEN` | 64 hex characters | none | Required: without it the container exits with `FRAMEFLOW_ADMIN_TOKEN is required`. |
| `FRAMEFLOW_DISPLAY_TOKENS` | `kitchen=<token>` | none | Comma-separated `display_id=token` pairs, one per display. |
| `FRAMEFLOW_SYNC_ENABLED` | `true` | `false` | Background sync, so new photos are picked up without `POST /sync`. |
| `FRAMEFLOW_SYNC_INTERVAL_SECONDS` | `300` | `300` | In **seconds**, greater than 0. The loop waits one full interval before its first run. |
| `FRAMEFLOW_LOG_LEVEL` | `INFO` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `FRAMEFLOW_ENVIRONMENT` | `production` | `development` | A label shown in logs and `/config`. |

Tokens must be at least 32 characters from `A-Z a-z 0-9 - _`; `openssl rand -hex 32` gives 64.
`kitchen` is the display ID: use any name of letters, digits, `-` and `_` (see
[Display Client Setup](display-setup.md#choose-a-display-id-and-token)). Leave
`FRAMEFLOW_DATABASE_PATH`, `FRAMEFLOW_GENERATED_PATH` and `FRAMEFLOW_HOST` unset: the defaults
put everything in `/app/data`, and the image always listens on port 8000.

To use a token in a command without printing it, read it into a variable:

```bash
ADMIN=$(sed -n 's/^FRAMEFLOW_ADMIN_TOKEN=//p' ~/frameflow/frameflow.env)
KITCHEN=$(sed -n 's/^FRAMEFLOW_DISPLAY_TOKENS=kitchen=//p' ~/frameflow/frameflow.env)
```

(The second line assumes `kitchen` is the only display.)

Reference libraries (shared albums) also need `FRAMEFLOW_LINK_KEY`; add it when you add the
first one (see [Reference libraries](security.md#reference-libraries-link-key-and-operator-cli)).

The reference sync worker ships **off**: with `FRAMEFLOW_REFERENCE_SYNC_ENABLED` unset or
`false`, FrameFlow makes no provider calls and logs
`Reference sync worker not started: FRAMEFLOW_REFERENCE_SYNC_ENABLED is false` at startup.
Turn it on only when you are ready for reference libraries to be polled; see
[Reference sync worker](../operations.md#reference-sync-worker).

## Compose file

Copy the production example next to the configuration file:

```bash
cp docs/examples/compose.prod.yml ~/frameflow/compose.yml
```

[`compose.prod.yml`](../examples/compose.prod.yml):

```yaml
name: frameflow

services:
  frameflow:
    image: frameflow:1.2.0
    container_name: frameflow
    restart: unless-stopped
    env_file:
      - frameflow.env
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - ${HOME}/frameflow/photos:/photos:ro
      - frameflow-data:/app/data

volumes:
  frameflow-data:
    name: frameflow-data
```

- **Image and restart:** the locally built `frameflow:1.2.0`, restarted by Docker unless you
  stop it. **Unverified:** that OrbStack starts `unless-stopped` containers again when it
  launches after a reboot; OrbStack's docs do not say. Check it in the
  [verification checklist](#first-deploy-verification-checklist).
- **Photos:** mounted read-only at `/photos`. FrameFlow never modifies originals (ADR-0004).
  Change the left side if your photos live elsewhere.
- **Data:** the named volume `frameflow-data` at `/app/data` holds the database
  (`/app/data/frameflow.db`) and display JPEGs (`/app/data/generated`). A new named volume
  takes its ownership from the image, so it is writable by the container's `frameflow` user.
- **Port:** published on `127.0.0.1` only. `cloudflared` on the same Mac reaches it; the LAN
  does not.
- **Healthcheck:** no `healthcheck:` key, so the image's own `HEALTHCHECK` (`GET /health`
  every 30 seconds) applies. `/health` is `503` when the database cannot take a write, so the
  container shows `unhealthy` after about 90 seconds. Docker Compose does not restart an
  unhealthy container: run `docker compose restart frameflow`. A Compose `healthcheck` would override it: "Your Compose file can
  override the values set in the Dockerfile"
  ([Compose file reference: healthcheck](https://docs.docker.com/reference/compose-file/workload-spec/#healthcheck)).

**How OrbStack shares `/Users` paths:** bind mounts of Mac paths "work seamlessly as they
would on Linux": use the normal `/Users/<you>/...` path
([OrbStack file sharing](https://docs.orbstack.dev/docker/file-sharing)). Compose expands
`${HOME}` from your shell. Bind mounts go through macOS file sharing and are slower than
volumes, which is why the database lives in a named volume. You can browse volumes from the
Mac at `~/OrbStack/docker`.

**Do not deploy with the repository's `docker-compose.yml`.** It is for development only: it
sets `FRAMEFLOW_AUTH_DISABLED=true`, which opens every route, and runs with `--reload`.

> **Linux:** the photo files must be readable by the container user (the files need
> world-read permission, or a group the container user is in). See
> [Storage mount](deployment.md#storage-mount).

## First start and checks

```bash
cd ~/frameflow
docker compose up -d
docker compose ps                   # STATUS shows "(healthy)" within about a minute
docker compose logs frameflow
```

The log should show `FrameFlow starting (environment=production, library=/photos, ...,
sync_enabled=True)` and `auth=enabled displays=1`.

Put a few photos in `~/frameflow/photos`, then check each layer:

```bash
curl http://127.0.0.1:8000/health
# {"status":"ok"}

ADMIN=$(sed -n 's/^FRAMEFLOW_ADMIN_TOKEN=//p' ~/frameflow/frameflow.env)
curl -X POST -H "Authorization: Bearer $ADMIN" http://127.0.0.1:8000/sync
# {"status":"ok","photos_processed":...,"sync_completed_at":"..."}

curl -H "Authorization: Bearer $ADMIN" http://127.0.0.1:8000/status
```

In the `/status` response, `photo_count` is the number of photos in rotation, and
`last_sync_photos_skipped` with `last_sync_skipped_files` lists files sync could not store
(unreadable files and duplicates). See
[`GET /status` example response](../operations.md#get-status-example-response).

Fetch one display image, save it, and open it:

```bash
KITCHEN=$(sed -n 's/^FRAMEFLOW_DISPLAY_TOKENS=kitchen=//p' ~/frameflow/frameflow.env)
curl -s -o /tmp/frameflow-test.jpg -w '%{http_code} %{content_type}\n' \
  "http://127.0.0.1:8000/displays/kitchen/photo.jpg?token=$KITCHEN"
# 200 image/jpeg
open /tmp/frameflow-test.jpg
```

## Named Cloudflare Tunnel

This creates a second, separate named tunnel called `frameflow`. It does not use, change or
depend on `~/.cloudflared/config.yml` or any tunnel service already running on the Mac: it
gets its own credentials file, its own config file, and its own launchd job, and every
`run` command passes `--config` explicitly.

Sources: [Create a locally-managed tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/create-local-tunnel/),
[Configuration file](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/configuration-file/),
[Tunnel permissions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/tunnel-permissions/).

### 1. Install cloudflared

```bash
brew install cloudflared
cloudflared --version
```

([Downloads](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/))

### 2. Log in (only if there is no cert.pem)

```bash
ls -l ~/.cloudflared/cert.pem
```

- **No such file:** run `cloudflared tunnel login`, and in the browser select the zone for
  `<your-domain>`. It writes `~/.cloudflared/cert.pem`.
- **The file exists** (for example, another tunnel on this Mac was set up from it): skip
  `login`. `cloudflared` will not overwrite it: it prints "You have an existing certificate at
  ... which login would overwrite" and does nothing (and still exits 0, per
  [login.go](https://github.com/cloudflare/cloudflared/blob/master/cmd/cloudflared/tunnel/login.go)).
  Do not delete or move it, because other tunnels may rely on it for management. Reuse it:
  Cloudflare documents cert.pem as "Account-wide", allowing users "to create, delete, and
  manage all tunnels for the account"
  ([Tunnel permissions](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/tunnel-permissions/)).

cert.pem is only needed for managing tunnels (create, route, delete), not for running one
([Tunnel terms](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/local-tunnel-terms/)).

### 3. Create the tunnel

```bash
cloudflared tunnel create frameflow
# Tunnel credentials written to /Users/<you>/.cloudflared/<UUID>.json ...
# Created tunnel frameflow with id <UUID>
```

This writes a new credentials file, `~/.cloudflared/<UUID>.json`, and touches nothing else.
Note the UUID.

**Unverified:** whether `tunnel create` and `tunnel route dns` read any setting from an
existing `~/.cloudflared/config.yml` when it is present (they do not change it). If the
commands behave unexpectedly, run `cloudflared tunnel list` and check that `frameflow` has
its own UUID.

### 4. Route DNS

```bash
cloudflared tunnel route dns frameflow frame.nathanbeck.app
```

This creates a CNAME `frame` → `<UUID>.cfargotunnel.com`. It fails if a record for that
hostname already exists; check the dashboard before adding `--overwrite-dns`, so you never
overwrite another service's record.

`route dns` acts on the zone selected when cert.pem was created. If you reused an existing
cert.pem that was created for a different zone, add the CNAME by hand in the Cloudflare
dashboard instead (DNS → Records → Add record: type CNAME, name `frame`, target
`<UUID>.cfargotunnel.com`, proxied).
**Unverified:** that zone behavior is read from the cloudflared source, not from
Cloudflare's docs.

### 5. Write the FrameFlow-only config file

Create `~/.cloudflared/frameflow.yml` (a new file; `config.yml` stays as it is). Use absolute
paths, with your UUID and username:

```yaml
tunnel: <UUID>
credentials-file: /Users/<you>/.cloudflared/<UUID>.json

ingress:
  - hostname: frame.nathanbeck.app
    service: http://127.0.0.1:8000
  - service: http_status:404
```

The last rule is the required catch-all ("Configuration files that contain ingress rules must
always include a catch-all rule"). Check the file, then run the tunnel in the foreground once:

```bash
cloudflared tunnel --config ~/.cloudflared/frameflow.yml ingress validate
cloudflared tunnel --config ~/.cloudflared/frameflow.yml ingress rule https://frame.nathanbeck.app/health
cloudflared tunnel --config ~/.cloudflared/frameflow.yml run frameflow
```

`--config` belongs to `tunnel`, before `run`. With the credentials file named in the config,
`run` does not need cert.pem. Stop it with Ctrl-C once `curl https://frame.nathanbeck.app/health`
answers.

### 6. Run it as a launchd service

**Do not use `cloudflared service install` or `brew services start cloudflared` for this
tunnel.** Both install a single fixed service (`com.cloudflare.cloudflared` or
`homebrew.mxcl.cloudflared`) that runs `cloudflared` with no arguments, so it reads the
default `config.yml`
([macOS service docs](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/do-more-with-tunnels/local-management/as-a-service/macos/),
[macos_service.go](https://github.com/cloudflare/cloudflared/blob/master/cmd/cloudflared/macos_service.go),
[Homebrew formula](https://github.com/Homebrew/homebrew-core/blob/master/Formula/c/cloudflared.rb)).
A second install would collide with, or replace, an existing tunnel service.

**Unverified:** Cloudflare documents no way to run a second tunnel as a macOS service. The
launch agent below is modeled on the plist `cloudflared service install` generates
(`RunAtLoad`, `KeepAlive` with `SuccessfulExit` false, `ThrottleInterval` 5), with its own
label, its own config file and its own logs. It is a per-user agent, which runs while you are
logged in: the same condition OrbStack needs (see [Keep the Mac available](#keep-the-mac-available)).

Save as `~/Library/LaunchAgents/app.frameflow.tunnel.plist`, replacing `<you>` (paths in a
plist must be absolute; check the binary path with `which cloudflared`):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>app.frameflow.tunnel</string>
    <key>ProgramArguments</key>
    <array>
        <string>/opt/homebrew/bin/cloudflared</string>
        <string>tunnel</string>
        <string>--config</string>
        <string>/Users/<you>/.cloudflared/frameflow.yml</string>
        <string>run</string>
        <string>frameflow</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>ThrottleInterval</key>
    <integer>5</integer>
    <key>StandardOutPath</key>
    <string>/Users/<you>/Library/Logs/frameflow-tunnel.out.log</string>
    <key>StandardErrorPath</key>
    <string>/Users/<you>/Library/Logs/frameflow-tunnel.err.log</string>
</dict>
</plist>
```

Load it and check it (`man launchctl`):

```bash
plutil -lint ~/Library/LaunchAgents/app.frameflow.tunnel.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/app.frameflow.tunnel.plist
launchctl print gui/$(id -u)/app.frameflow.tunnel | grep -E 'state|pid'
tail -n 20 ~/Library/Logs/frameflow-tunnel.err.log    # look for "Registered tunnel connection"
```

To stop it: `launchctl bootout gui/$(id -u)/app.frameflow.tunnel`. To restart it:
`launchctl kickstart -k gui/$(id -u)/app.frameflow.tunnel`. The existing tunnel's service is
not affected by any of these.

Each `cloudflared` picks its own metrics port from 20241–20245, so two tunnels on one Mac do
not clash ([Tunnel metrics](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/monitor-tunnels/metrics/)).

> **Linux:** with no other tunnel on the host, Cloudflare's `sudo cloudflared service install`
> runs the tunnel at boot from `/etc/cloudflared/config.yml`. With another tunnel already
> installed that way, write a separate systemd unit that runs
> `cloudflared tunnel --config /etc/cloudflared/frameflow.yml run frameflow`.
> **Unverified:** neither Linux path has been checked against Cloudflare's Linux service docs
> or run for this guide.

### 7. Verify from outside the LAN

From a phone on cellular data (Wi-Fi off), open `https://frame.nathanbeck.app/health`, or
from a laptop tethered to the phone:

```bash
curl https://frame.nathanbeck.app/health
# {"status":"ok"}
```

## Connect DAKboard

Follow [Display Client Setup](display-setup.md#configure-dakboard). In short: add a
**Photo** block with a URL source and paste

```
https://frame.nathanbeck.app/displays/kitchen/photo.jpg?token=<kitchen token>
```

This form (form 1) was verified on DAKboard hardware: the device itself fetches the image from
its home network, and it sends no `HEAD` requests. Set the block's refresh interval to
**15 minutes** for a display you look at often (5–60 minutes all work; every fetch shows the
next photo). See [Refresh interval](display-setup.md#refresh-interval).

## Optional hardening

The display URL carries its token: **treat it as a password**. Anyone with it can fetch that
display's photos. Cloudflare records full request URLs, including that token, in its logs and
analytics. See [Security Operations](security.md) for where tokens can leak and how to
rotate one.

- **Cloudflare Access** protects the [admin page](admin-access.md) with an identity login.
  The Access application covers `/admin` only, so `/displays/` never meets Access. See
  [Cloudflare Access](security.md#cloudflare-access-optional-extra-layer).
- **WAF custom rule:** you can run admin commands on the Mac itself against
  `http://127.0.0.1:8000`, so the public hostname only needs `/health`, `/displays/`, the
  [admin page](admin-access.md) and its Access login paths. A custom rule for the hostname
  with action **Block** and this expression keeps the admin API routes and the API docs off
  the internet
  ([WAF custom rules](https://developers.cloudflare.com/waf/custom-rules/create-dashboard/)):

    ```
    not (http.request.uri.path eq "/health"
         or starts_with(http.request.uri.path, "/displays/")
         or http.request.uri.path eq "/admin"
         or starts_with(http.request.uri.path, "/admin/")
         or starts_with(http.request.uri.path, "/cdn-cgi/access/"))
    ```

    If you do not use the admin page, leave out the last three lines.
    **Unverified:** this exact expression has not been tested in a Cloudflare dashboard.

## Day-2 operations

All commands run from `~/frameflow`.

### Adding photos

Copy photos into `~/frameflow/photos`. Background sync picks them up within
`FRAMEFLOW_SYNC_INTERVAL_SECONDS` (5 minutes here). To pick them up now:

```bash
ADMIN=$(sed -n 's/^FRAMEFLOW_ADMIN_TOKEN=//p' ~/frameflow/frameflow.env)
curl -X POST -H "Authorization: Bearer $ADMIN" http://127.0.0.1:8000/sync
```

Removed photos leave the rotation at the next sync. Copy finished files only: a HEIC that is
still downloading fails to decode and is skipped (it shows in `/status`).

### Upgrading to a future release

Back up first (below), then build the new tag and switch the image:

```bash
cd ~/dev/frameflow
git fetch --tags
git checkout v<new version>
docker build -t frameflow:<new version> .
cd ~/frameflow
# edit compose.yml: image: frameflow:<new version>
docker compose up -d
docker compose logs frameflow
```

If the release changes the database schema, FrameFlow first copies the database to
`/app/data/frameflow.db.v<old version>.bak` inside the volume, and logs
`Backed up schema v<N> database before migrating`, then one `Migrated database schema to v<M>`
line per step. With background sync on, this happens at startup. An existing `.bak` is never
overwritten. Migrations are forward-only: to roll back, restore that backup **and** start the
previous image, as described in
[Migrations and rollback](../operations.md#migrations-and-rollback). In the container, the
file paths are `/app/data/frameflow.db` and `/app/data/frameflow.db.v<N>.bak`. With the
container stopped, run the restore as the image's `frameflow` user, for example:

```bash
docker compose down
docker run --rm -v frameflow-data:/app/data frameflow:1.2.0 \
  sh -c 'cd /app/data && for s in "" -wal -shm -journal; do [ ! -e frameflow.db$s ] || mv frameflow.db$s frameflow.db.upgraded$s || exit 1; done && cp frameflow.db.v<N>.bak frameflow.db'
# set image: back to the previous tag in compose.yml, then:
docker compose up -d
```

Always move the `-wal`, `-shm` and `-journal` files with the database, as above: SQLite could
apply a leftover one to the restored file and corrupt it.

**If the release did not change the schema** (no `Migrated database schema` line), there is
nothing to restore: set the previous tag and run `docker compose up -d`. The database stays in
WAL mode (ADR-0016), which every FrameFlow image can open.

Keep the previous image (`docker image ls frameflow`) until the new release has run for a
while.

### Backups

The database is the only state FrameFlow keeps (display JPEGs are regenerated). Take a
consistent copy with SQLite's online backup API while FrameFlow runs, then copy it out of the
volume:

```bash
mkdir -p ~/frameflow/backups
docker compose exec frameflow python -c "import sqlite3; s = sqlite3.connect('/app/data/frameflow.db'); d = sqlite3.connect('/app/data/backup.db'); s.backup(d); d.execute('PRAGMA journal_mode=DELETE'); d.close()"
docker compose cp frameflow:/app/data/backup.db ~/frameflow/backups/frameflow-$(date +%Y%m%d).db
docker compose exec frameflow rm /app/data/backup.db
```

Do not copy `frameflow.db` itself while FrameFlow runs: recent changes are in
`frameflow.db-wal` (ADR-0016). `PRAGMA journal_mode=DELETE` makes the copy one self-contained
file.

If you use reference libraries, `frameflow.env` holds `FRAMEFLOW_LINK_KEY`: keep its backup
apart from the database backups, since the database's stored links are useless without it
(see [Reference libraries](security.md#reference-libraries-link-key-and-operator-cli)).

Also back up `~/frameflow/frameflow.env`, `~/frameflow/compose.yml`,
`~/.cloudflared/frameflow.yml` with its `<UUID>.json`, and the photo folder. See
[Backup and Restore](backup-restore.md).

### Logs, restart, stop

```bash
docker compose logs -f frameflow         # follow FrameFlow logs (Ctrl-C to stop following)
docker compose logs --since 1h frameflow
docker compose restart frameflow         # restart the process (does not reread frameflow.env)
docker compose up -d --force-recreate    # recreate the container: rereads frameflow.env
docker compose stop                      # stop; stays stopped after a reboot
docker compose up -d                     # start again (also applies compose.yml changes)
tail -f ~/Library/Logs/frameflow-tunnel.err.log    # tunnel logs
```

### Rotating a token

Settings are read only at startup.

```bash
NEW=$(openssl rand -hex 32)
sed -i '' "s/^FRAMEFLOW_DISPLAY_TOKENS=kitchen=.*/FRAMEFLOW_DISPLAY_TOKENS=kitchen=$NEW/" ~/frameflow/frameflow.env
docker compose up -d --force-recreate
```

(On Linux, `sed -i` takes no `''`.) For the admin token, change the `FRAMEFLOW_ADMIN_TOKEN=`
line the same way. After a display token changes, paste the new URL into the DAKboard Photo
block; until then that display gets `401`. See [Rotate a token](security.md#rotate-a-token).

`docker compose restart` restarts the existing container with its old environment
([docker compose restart](https://docs.docker.com/reference/cli/docker/compose/restart/)), so
recreate it. `--force-recreate` is safe: the data is in the volume.
**Unverified:** whether a plain `docker compose up -d` also notices an `env_file` change;
`--force-recreate` does not depend on it.

## Troubleshooting

| Symptom | Likely cause | Check and fix |
|---|---|---|
| DAKboard shows a broken or stale image; `https://frame.<your-domain>/health` times out or shows a Cloudflare error page | Mac asleep, or rebooted and waiting at the login or FileVault screen | Wake or log in to the Mac. Then set up [Keep the Mac available](#keep-the-mac-available). |
| `docker version` shows no **Server** section; `curl http://127.0.0.1:8000/health` fails | OrbStack not running | Open OrbStack, check **Start at login**, then `docker compose ps`. If the container is not up, `docker compose up -d`. |
| `curl http://127.0.0.1:8000/health` works on the Mac, but the public URL shows a Cloudflare error page | Tunnel down | `launchctl print gui/$(id -u)/app.frameflow.tunnel`, read `~/Library/Logs/frameflow-tunnel.err.log`, then `launchctl kickstart -k gui/$(id -u)/app.frameflow.tunnel`. |
| `401 Missing or invalid token.` | Wrong token, unknown display ID, admin token used on a display URL, or settings changed without recreating the container | [401 troubleshooting](display-setup.md#401-missing-or-invalid-token) |
| `503 No photos available.` | Empty photo folder, or no sync has run yet | [503 troubleshooting](display-setup.md#503-no-photos-available) |
| Photos not changing | One photo in rotation, a long DAKboard refresh interval, or two displays sharing a display ID | [Photos not changing](display-setup.md#photos-not-changing) |

Also see [Display Client Setup troubleshooting](display-setup.md#troubleshooting).

## First-deploy verification checklist

Record the results (date, host, image tag) in [Deployment](deployment.md#supported-runtime)
and on issue #116.

- [ ] `docker version` shows Client and Server; `docker compose ps` shows `frameflow`
      `(healthy)`
- [ ] Logs show `auth=enabled displays=1` and `sync_enabled=True`
- [ ] `/health`, `POST /sync` and `/status` answer on `127.0.0.1:8000`; `photo_count` matches
      the folder; `last_sync_skipped_files` lists nothing unexpected
- [ ] The saved display image opens and is a photo from the folder
- [ ] `https://frame.<your-domain>/health` answers from a phone on cellular
- [ ] The existing tunnel on the Mac still works, and `~/.cloudflared/config.yml` is unchanged
- [ ] DAKboard shows a photo, and it changes after the refresh interval
- [ ] A photo added to the folder is shown after the sync interval, with no manual sync
- [ ] Reboot the Mac: it logs in by itself, OrbStack starts, the container comes back
      (`restart: unless-stopped`), the tunnel comes back, and DAKboard shows photos again with
      no manual step

**Docker migration checks (deferred from issue #116).** A fresh install has nothing to
migrate: the database is created at the current schema and no `.bak` is written. These checks
apply to an upgrade from a v5 database (FrameFlow v1.1.x), or to a test run seeded with a copy
of a v5 database. A test run that leaves the real volume alone:

```bash
docker volume create frameflow-v5-test
# Seed the copy as the image's frameflow user, so the file is owned like a real database.
docker run --rm -i -v frameflow-v5-test:/app/data frameflow:1.2.0 \
  sh -c 'cat > /app/data/frameflow.db' < /path/to/copy-of-v5.db
docker run -d --name frameflow-v5-test -v frameflow-v5-test:/app/data \
  -v ~/frameflow/photos:/photos:ro --env-file ~/frameflow/frameflow.env frameflow:1.2.0
docker logs frameflow-v5-test 2>&1 | grep -E 'Backed up schema|Migrated database'
docker exec frameflow-v5-test ls -l /app/data
docker restart frameflow-v5-test
docker logs --since 1m frameflow-v5-test 2>&1 | grep -E 'Backed up schema|Migrated database'
# Clean up:
docker rm -f frameflow-v5-test
docker volume rm frameflow-v5-test
```

- [ ] The log shows `Backed up schema v5 database before migrating: /app/data/frameflow.db.v5.bak`
      followed by `Migrated database schema to v6`
- [ ] `/app/data/frameflow.db.v5.bak` exists, owned by `frameflow` (`ls -l` shows
      `frameflow frameflow`)
- [ ] After a restart, the log shows no new backup or migration lines (the database is already
      v6, so nothing re-migrates)

The migration runs at startup here because background sync is on; with sync off, it runs on
the first request that opens the database.
