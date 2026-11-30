# Security and Privacy Architecture

FrameFlow handles personal photos and provider credentials. Security and privacy must be designed from the start.

## Data sensitivity

Sensitive data includes:

- photo originals
- generated images
- provider credentials
- display tokens
- metadata such as timestamps and album names
- logs that may include file paths or provider identifiers

## Privacy defaults

- Do not send photos to third-party services unless a user explicitly configures a provider or processing plugin that requires it.
- Do not log secrets.
- Do not expose admin endpoints publicly by default.
- Prefer local network deployment for initial releases.
- Document all persistent data locations.

## Token model

Implemented in ADR-0011. Each display has a long-lived token in `FRAMEFLOW_DISPLAY_TOKENS`, sent in the display URL because DAKboard cannot send headers. Display tokens are scoped to one display's delivery route. Admin routes need a separate admin token sent only as a Bearer header. `/health` is the only open route. See [Security Operations](../operations/security.md).

## Secrets

Secrets should be provided through environment variables, mounted secret files, or a local config mechanism. Secrets should never be committed.

## Remote access

FrameFlow authenticates every route except `/health`, but it does not terminate HTTPS. Expose it through Cloudflare Tunnel or a reverse proxy. Cloudflare Access can be added in front of the admin routes as an extra layer.

## Logging

Logs should prioritize operational usefulness without leaking private data. Avoid logging full provider payloads, access tokens, or public delivery URLs with tokens.
