# SPDX-License-Identifier: Apache-2.0
"""Cloudflare Access JWT verification for the admin page (ADR-0015).

Every failure raises AccessDeniedError with a fixed reason; the caller turns all of them into one
identical 403. Nothing here logs or returns the token or its claims.
"""

import http.client
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt

from frameflow import __version__
from frameflow.config import AdminPageSettings
from frameflow.config.loader import normalize_email
from frameflow.infrastructure.logging import get_logger

ACCESS_JWT_HEADER = "Cf-Access-Jwt-Assertion"
ALGORITHM = "RS256"
CLOCK_SKEW_SECONDS = 60
KEY_REFRESH_INTERVAL_SECONDS = 60.0
KEY_MAX_AGE_SECONDS = 3600.0
FETCH_TIMEOUT_SECONDS = 5.0
MAX_CERTS_BYTES = 64 * 1024
MAX_TOKEN_BYTES = 8 * 1024
REQUIRED_CLAIMS = ["exp", "nbf", "iss", "aud", "sub", "email"]

_logger = get_logger("frameflow.security.access_jwt")

Fetch = Callable[[str], bytes]


class AccessDeniedError(Exception):
    """The request may not use /admin. reason is a fixed word, never request data."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class KeyFetchError(Exception):
    """The Access key set could not be fetched or parsed."""


@dataclass(frozen=True)
class AdminIdentity:
    """The signed-in operator, from a verified Access JWT."""

    email: str
    sub: str


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None  # urllib then raises HTTPError for the 3xx


def fetch_certs(url: str) -> bytes:
    """GET the Access certs URL: 5 s timeout, no redirects, body capped at 64 KiB."""

    opener = build_opener(_NoRedirect)
    request = Request(  # noqa: S310 (https URL built from settings, never from the token)
        url, headers={"User-Agent": f"frameflow/{__version__}", "Accept": "application/json"}
    )
    with opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
        if response.status != 200:
            raise KeyFetchError(f"status {response.status}")
        data: bytes = response.read(MAX_CERTS_BYTES + 1)
    if len(data) > MAX_CERTS_BYTES:
        raise KeyFetchError("response too large")
    return data


def parse_certs(data: bytes) -> dict[str, jwt.PyJWK]:
    """Return the RSA keys of a JWKS document by kid. Other keys are skipped."""

    document = json.loads(data)
    if not isinstance(document, dict) or not isinstance(document.get("keys"), list):
        raise KeyFetchError("no keys list")
    keys: dict[str, jwt.PyJWK] = {}
    for item in document["keys"]:
        if not isinstance(item, dict) or item.get("kty") != "RSA":
            continue
        kid = item.get("kid")
        if not isinstance(kid, str) or not kid:
            continue
        try:
            keys[kid] = jwt.PyJWK(item, algorithm=ALGORITHM)
        except jwt.PyJWTError:
            continue
    return keys


class AccessKeySet:
    """The Access signing keys, fetched lazily and cached.

    An unknown kid, or keys older than an hour, cause a refetch, but at most one attempt
    (successful or not) per minute. A failed fetch keeps the old keys. The key map is replaced
    whole, never mutated, so readers need no lock; the lock makes fetches single-flight.
    """

    def __init__(
        self,
        certs_url: str,
        fetch: Fetch = fetch_certs,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._certs_url = certs_url
        self._fetch = fetch
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: Mapping[str, jwt.PyJWK] = {}
        self._fetched_at: float | None = None
        self._attempted_at: float | None = None

    def get(self, kid: str) -> jwt.PyJWK:
        key = self._keys.get(kid)
        fetched_at = self._fetched_at
        stale = fetched_at is None or self._clock() - fetched_at >= KEY_MAX_AGE_SECONDS
        if key is None or stale:
            self._refresh()
            key = self._keys.get(kid)
        if key is not None:
            return key
        raise AccessDeniedError("keys_unavailable" if self._fetched_at is None else "unknown_kid")

    def _refresh(self) -> None:
        with self._lock:
            now = self._clock()
            last = self._attempted_at
            if last is not None and now - last < KEY_REFRESH_INTERVAL_SECONDS:
                return
            self._attempted_at = now
            try:
                keys = parse_certs(self._fetch(self._certs_url))
            except (OSError, ValueError, http.client.HTTPException, KeyFetchError) as error:
                _logger.info("admin_access_keys: fetch failed (%s)", type(error).__name__)
                return
            if not keys:
                # An empty or non-RSA key list counts as a failed fetch: keep the old keys.
                _logger.info("admin_access_keys: fetch failed (%s)", "no keys")
                return
            self._keys = keys
            self._fetched_at = now
            _logger.info("admin_access_keys: fetched %d key(s)", len(keys))


def verify_access_jwt(
    token: str | None, settings: AdminPageSettings, keys: AccessKeySet
) -> AdminIdentity:
    """Verify a Cf-Access-Jwt-Assertion value (ADR-0015) or raise AccessDeniedError."""

    if not token:
        raise AccessDeniedError("missing_header")
    if len(token) > MAX_TOKEN_BYTES:
        raise AccessDeniedError("bad_header")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise AccessDeniedError("bad_header") from None
    kid = header.get("kid")
    if header.get("alg") != ALGORITHM or not isinstance(kid, str) or not kid:
        raise AccessDeniedError("bad_header")
    key = keys.get(kid)
    try:
        claims = jwt.decode(
            token,
            key.key,
            algorithms=[ALGORITHM],
            audience=settings.audience,
            issuer=settings.issuer,
            leeway=CLOCK_SKEW_SECONDS,
            options={"require": REQUIRED_CLAIMS},
        )
    except jwt.ExpiredSignatureError:
        raise AccessDeniedError("expired") from None
    except jwt.ImmatureSignatureError:
        raise AccessDeniedError("not_yet_valid") from None
    except jwt.InvalidIssuerError:
        raise AccessDeniedError("bad_issuer") from None
    except jwt.InvalidAudienceError:
        raise AccessDeniedError("bad_audience") from None
    except jwt.MissingRequiredClaimError:
        raise AccessDeniedError("missing_claim") from None
    except jwt.InvalidSignatureError:
        raise AccessDeniedError("bad_signature") from None
    except jwt.PyJWTError:
        raise AccessDeniedError("bad_token") from None

    email, sub = claims.get("email"), claims.get("sub")
    if not isinstance(email, str) or not isinstance(sub, str) or not sub:
        raise AccessDeniedError("missing_claim")
    if normalize_email(email) not in settings.emails:
        raise AccessDeniedError("email_not_allowed")
    return AdminIdentity(email=email.strip(), sub=sub)
