# SPDX-License-Identifier: Apache-2.0
"""Response headers and CSRF tokens for /admin (ADR-0015)."""

import hashlib
import hmac
import secrets
from collections.abc import Callable

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

ADMIN_PREFIX = "/admin"
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": CONTENT_SECURITY_POLICY,
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
DEFAULT_CACHE_CONTROL = "no-store"

# Per process: a restart invalidates open forms, which then reload (ADR-0015).
_CSRF_KEY = secrets.token_bytes(32)


def csrf_token(sub: str) -> str:
    """Return the CSRF token for the Access subject: an HMAC of sub with the process key."""

    return hmac.new(_CSRF_KEY, sub.encode(), hashlib.sha256).hexdigest()


def verify_csrf(sub: str, token: str | None) -> bool:
    """Return True if token is this process's CSRF token for sub (constant-time compare)."""

    return token is not None and hmac.compare_digest(csrf_token(sub), token)


def is_admin_path(path: str) -> bool:
    return path == ADMIN_PREFIX or path.startswith(ADMIN_PREFIX + "/")


class AdminHeadersMiddleware:
    """Add the ADR-0015 headers to every /admin response while the admin page is on.

    Pure ASGI, so 403s, 404s, redirects and static files all pass through one place. With
    the page off, /admin responses are left exactly like any other 404. Cache-Control is
    no-store unless the route set its own (static files only).
    """

    def __init__(self, app: ASGIApp, enabled: Callable[[], bool]) -> None:
        self.app = app
        self._enabled = enabled

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not is_admin_path(scope["path"]) or not self._enabled():
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                if "cache-control" not in headers:
                    headers["Cache-Control"] = DEFAULT_CACHE_CONTROL
            await send(message)

        await self.app(scope, receive, send_with_headers)
