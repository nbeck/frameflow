# Deployment

FrameFlow is Docker-first. For a start-to-finish walkthrough (Mac mini with OrbStack,
Cloudflare Tunnel, DAKboard), see the [Deployment Guide](deploy-guide.md).

## Build the image first

No FrameFlow image is published to a registry (see
[Third-party licensing](#third-party-licensing)), so build it from a release tag before
running any command on this page:

```bash
git checkout v1.2.0
docker build -t frameflow:1.2.0 .
```

## Initial deployment target

- Raspberry Pi 4 or 5, mini PC, NAS, or home server
- Docker and Docker Compose
- Persistent data directory mounted into the container
- SQLite database stored on persistent storage

## Storage mount

The image declares `VOLUME /app/data`, owned by the `frameflow` user. With the default
settings, everything FrameFlow writes lands there:

| Setting | Default | In the container |
|---|---|---|
| `FRAMEFLOW_DATABASE_PATH` | `data/frameflow.db` | `/app/data/frameflow.db` |
| `FRAMEFLOW_GENERATED_PATH` | `data/generated` | `/app/data/generated/` (display JPEGs) |

Mount persistent storage at `/app/data`, and mount the photo library separately (read-only is
fine, because originals are never written):

```bash
docker run -d --name frameflow \
  -v frameflow-data:/app/data \
  -v /srv/photos:/photos:ro \
  -e FRAMEFLOW_PHOTO_LIBRARY=/photos \
  -e FRAMEFLOW_SYNC_ENABLED=true \
  -e FRAMEFLOW_SYNC_INTERVAL_SECONDS=300 \
  --env-file /srv/frameflow/tokens.env \
  -p 127.0.0.1:8000:8000 \
  --restart unless-stopped \
  frameflow:1.2.0
```

`tokens.env` holds `FRAMEFLOW_ADMIN_TOKEN` and `FRAMEFLOW_DISPLAY_TOKENS` (see
[Security Operations](security.md#configure-tokens)). Keep it out of version control and
readable only by you. Without an admin token the container exits at startup with
`FRAMEFLOW_ADMIN_TOKEN is required`.

`FRAMEFLOW_SYNC_ENABLED=true` turns on background sync (default `false`), so photos added to
the library are picked up without calling `POST /sync`. `FRAMEFLOW_SYNC_INTERVAL_SECONDS` is in
seconds (default `300`), and the loop waits one full interval before its first run. Run
`POST /sync` once after the first start.

- A named volume (`frameflow-data` above) takes its ownership from the image the first time it
  is created, so it is writable by `frameflow`.
- A host directory (bind mount) keeps its host ownership. Make it writable by the container
  user first. The user ID is printed by `docker run --rm --entrypoint id frameflow:1.2.0 -u`.
- Without any mount, Docker creates an anonymous volume, and the data is lost when the
  container is removed.
- `data/generated` can be deleted at any time; display JPEGs are regenerated on demand. Keep it
  outside the photo library (startup fails otherwise).

## Networking

FrameFlow requires an admin token and per-display tokens by default (ADR-0011); `/health` is the
only open route. It does not terminate HTTPS. Reach it through Cloudflare Tunnel or a reverse
proxy, and publish the container port on `127.0.0.1` only (as above) when `cloudflared` or the
proxy runs on the same host. DAKboard needs a public HTTPS URL (see
[Display Client Setup](display-setup.md#configure-dakboard)).

`FRAMEFLOW_AUTH_DISABLED=true` turns authentication off. Use it only for local development;
startup fails if it is combined with any token. See [Security Operations](security.md) for
token rotation, Cloudflare Access, and which logs can record display tokens.

## Backups

Back up:

- SQLite database
- configuration
- originals
- secrets or credential recovery process

Generated derivatives can be rebuilt, but backing them up may reduce recovery time.

## Supported runtime

FrameFlow is not deployed to production yet. The Docker image is the reference runtime:
it runs Python 3.14 (`python:3.14-slim`) with the dependency versions pinned in `uv.lock`,
on linux/amd64 and linux/arm64. CI tests Python 3.12, 3.13 and 3.14, but 3.14 is the
version to run in production. When you deploy, record the host and image tag here.

The image runs as the non-root `frameflow` user. At startup, `FRAMEFLOW_PHOTO_LIBRARY` must
point at an existing directory (mount your library there). The database and generated files
default to the `/app/data` volume (see [Storage mount](#storage-mount)); if you move either
with `FRAMEFLOW_DATABASE_PATH` or `FRAMEFLOW_GENERATED_PATH`, the new path must be writable by
`frameflow`.

## Third-party licensing

HEIC/HEIF support comes from the `pillow-heif` package. Its binary wheels bundle native
libraries under licenses other than FrameFlow's Apache-2.0:

- `libx265` (HEVC encoder): GPL-2.0-or-later
- `libde265` (HEVC decoder) and `libheif`: LGPL-3.0

GPL obligations attach when the image is distributed. Running a self-built image on your own
hardware does not distribute it. Publishing a FrameFlow
Docker image to a registry, or otherwise redistributing it, requires a license review first.

The admin page ships three fonts under the SIL Open Font License 1.1: Figtree, Charis SIL
and Nunito. Their license texts and sources are in
`src/frameflow/api/admin/static/fonts/` and are included in the wheel and the image.
