# API Reference

The FrameFlow REST API is fully implemented as of v1.0.0.

The authoritative API reference — including all endpoint paths, request parameters, response schemas, status codes, and example responses — is in the [Operations Runbook](../operations.md#api-endpoints).

## Quick reference

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Process liveness check |
| `GET` | `/status` | Library path, photo count, sync state, and per-library status (`libraries`) |
| `GET` | `/config` | Active runtime configuration |
| `POST` | `/sync` | Trigger an immediate library sync |
| `GET` | `/photos` | List all available photos |
| `GET` | `/photos/next?client_id=<str>` | Deprecated: serve the next original photo |
| `GET` | `/displays/{display_id}/photo.jpg?token=<str>` | Serve the next display JPEG for a display |
| `GET` | `/photos/{photo_id}/thumbnail` | Serve a JPEG thumbnail |

All endpoints return JSON unless otherwise noted. `/photos/next`, `/photos/{photo_id}/thumbnail` and `/displays/...` return image files directly. Every endpoint except `/health` requires a token; see [Security Operations](../operations/security.md).

See the [Operations Runbook](../operations.md#api-endpoints) for full request and response documentation.
