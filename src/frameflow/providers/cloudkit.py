"""CloudKit share-link reference provider ("ck", OS 27 iCloud Shared Album links).

ADR-0013 and ADR-0014. The request shapes follow the spike 2 client: resolve the link
anonymously, list the album zone with `changes/zone` and a sync token, and look up masters
with `records/lookup`. A display rendition is fetched from its signed download URL, in
memory, with no credentials. Originals are never stored. The link token, the anonymous
token, signed URLs and response bodies never reach a log line, an exception message or a
returned object.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, NoReturn, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, OpenerDirector, Request, build_opener

from frameflow.infrastructure.logging import redact_secrets

from .models import ReferenceAsset, ReferenceListing, ReferenceState, RenditionRef
from .protocols import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceProviderError,
    RenditionGone,
    Throttled,
    TokenExpired,
)

LOGGER_NAME = "frameflow.providers.cloudkit"

CONTAINER_PATH = "/database/1/com.apple.photos.cloud/production"
RESOLVE_HOST = "ckdatabasews.icloud.com"
API_HOST_SUFFIX = ".icloud.com"
DOWNLOAD_HOST_SUFFIX = ".icloud-content.com"  # spike 2: cvws-h2.icloud-content.com
DOWNLOAD_MAX_BYTES = 64 * 1024 * 1024  # largest observed original: 3.3 MB
DOWNLOAD_PLACEHOLDER = "${f}"
DOWNLOAD_FILE_NAME = "photo.jpg"

REQUEST_TIMEOUT_SECONDS = 10.0
JSON_MAX_BYTES = 32 * 1024 * 1024
PAGE_RESULTS_LIMIT = 200
LOOKUP_BATCH_SIZE = 200
MAX_PAGES = 1000

DEFAULT_TOKEN_TTL_SECONDS = 1200.0  # tokenTTL 1,200,000 ms (spike 2)
TOKEN_RENEW_AFTER_SECONDS = 18 * 60.0
DEFAULT_RETRY_AFTER_SECONDS = 3600.0  # Throttled with no retryAfter (D5)

RENDITION_ORDER = ("resJPEGMed", "resJPEGLarge", "resOriginal")
VIDEO_TYPES = frozenset(
    {
        "com.apple.quicktime-movie",
        "public.mpeg-4",
        "public.movie",
        "public.avi",
        "public.video",
    }
)
_VIDEO_COMPLEMENT_MARKER = "VidCompl"

_REVOKED_CODES = frozenset({"NOT_FOUND", "ACCESS_DENIED", "SHARE_NOT_FOUND"})
_SYNC_TOKEN_REJECTED_CODES = frozenset({"BAD_REQUEST", "CHANGE_TOKEN_EXPIRED", "INVALID_ARGUMENTS"})
_ERROR_CODE = re.compile(r"^[A-Z][A-Z_]{0,63}$")
_UUID = re.compile(r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$")

JsonObject = dict[str, Any]


# --- Transport -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HttpRequest:
    """One HTTP request. The URL can hold secrets, so it is never part of the repr."""

    method: str
    url: str = field(repr=False)
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = field(default=None, repr=False)
    timeout: float = REQUEST_TIMEOUT_SECONDS
    max_bytes: int = JSON_MAX_BYTES


@dataclass(frozen=True, slots=True)
class HttpResponse:
    """One HTTP response of any status. Header names are lower case."""

    status: int
    headers: Mapping[str, str]
    body: bytes = field(repr=False)


class Transport(Protocol):
    """Sends one request. Returns every HTTP status as a response; raises TransportError."""

    def __call__(self, request: HttpRequest) -> HttpResponse: ...


class TransportError(Exception):
    """Network error, timeout, oversized response or refused redirect. No URL in the text."""


class _RedirectRefusedError(Exception):
    """A redirect pointed outside the allowed hosts."""


def host_allowed(url: str, suffixes: Iterable[str]) -> bool:
    """Return True if url is https on port 443 and its host ends with one of suffixes."""

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or port not in (None, 443) or not host:
        return False
    return any(host.endswith(suffix) for suffix in suffixes)


class _AllowlistRedirectHandler(HTTPRedirectHandler):
    """Follows a redirect only to an allowed host."""

    def __init__(self, suffixes: tuple[str, ...]) -> None:
        self._suffixes = suffixes

    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        if not host_allowed(newurl, self._suffixes):
            raise _RedirectRefusedError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_capped(stream: Any, max_bytes: int) -> bytes:
    body: bytes = stream.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise TransportError("response too large")
    return body


def _lower_headers(headers: Any) -> dict[str, str]:
    if headers is None:
        return {}
    return {str(name).lower(): str(value) for name, value in headers.items()}


class UrllibTransport:
    """The default transport: stdlib urllib, no new dependency.

    Every HTTP status comes back as an HttpResponse. Network errors and timeouts become
    TransportError with fixed text, raised outside the handler so no URL rides along as
    exception context. Redirects are followed only to allowed hosts.
    """

    def __init__(self, allowed_host_suffixes: Iterable[str] = (API_HOST_SUFFIX,)) -> None:
        self._opener: OpenerDirector = build_opener(
            _AllowlistRedirectHandler(tuple(allowed_host_suffixes))
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        failure: str | None = None
        response: HttpResponse | None = None
        try:
            urllib_request = Request(  # noqa: S310 - callers check scheme and host first
                request.url,
                data=request.body,
                method=request.method,
                headers=dict(request.headers),
            )
            with self._opener.open(urllib_request, timeout=request.timeout) as raw:
                response = HttpResponse(
                    status=raw.status,
                    headers=_lower_headers(raw.headers),
                    body=_read_capped(raw, request.max_bytes),
                )
        except HTTPError as exc:
            try:
                response = HttpResponse(
                    status=exc.code,
                    headers=_lower_headers(exc.headers),
                    body=_read_capped(exc, request.max_bytes),
                )
            except TransportError:
                failure = "response too large"
            except (OSError, http.client.HTTPException):
                response = HttpResponse(exc.code, _lower_headers(exc.headers), b"")
            finally:
                exc.close()
        except _RedirectRefusedError:
            failure = "redirect refused"
        except TransportError:
            failure = "response too large"
        except TimeoutError:
            failure = "timeout"
        except URLError as exc:
            failure = "timeout" if isinstance(exc.reason, TimeoutError) else "network error"
        except (OSError, http.client.HTTPException, ValueError):
            failure = "network error"
        if failure is not None or response is None:
            raise TransportError(failure or "network error")
        return response


# --- Adapter ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Zone:
    """What resolve returned, besides the anonymous token. In memory only."""

    zone_id: JsonObject = field(repr=False)
    zone_name: str
    zone_owner: str = field(repr=False)
    partition_host: str


class _SyncTokenRejectedError(Exception):
    """changes/zone refused the stored sync token (D6)."""


@dataclass(slots=True)
class _Changes:
    records: list[JsonObject]
    sync_token: str


@dataclass(slots=True)
class _Counts:
    skipped_videos: int = 0
    skipped_live_video_parts: int = 0
    fingerprint_mismatches: int = 0
    no_rendition: int = 0
    requests: int = 0


class CloudKitProvider:
    """The "ck" reference provider for one library."""

    provider: str = "ck"

    def __init__(
        self,
        library_id: str,
        link_token: str,
        *,
        transport: Transport | None = None,
        download_transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_request: Callable[[], None] | None = None,
    ) -> None:
        """transport carries the API calls; download_transport the rendition GETs.

        By default each is its own UrllibTransport, and the download one follows redirects
        only to the CDN host. A given transport is used for downloads too unless
        download_transport is also given (tests script both through one fake).

        on_request is called once for every HTTP request made (API calls and downloads), so a
        caller can keep a request budget (RM7a).
        """

        if not link_token or not link_token.strip():
            raise ValueError("link token must not be empty")
        self.library_id = library_id
        self._link_token = link_token.strip()
        self._transport: Transport = transport if transport is not None else UrllibTransport()
        self._download_transport: Transport
        if download_transport is not None:
            self._download_transport = download_transport
        elif transport is not None:
            self._download_transport = transport
        else:
            self._download_transport = UrllibTransport((DOWNLOAD_HOST_SUFFIX,))
        self._clock = clock
        self._on_request = on_request
        self._logger = logging.getLogger(LOGGER_NAME)
        self._anon_token: str | None = None
        self._token_issued_at = 0.0
        self._token_ttl = DEFAULT_TOKEN_TTL_SECONDS
        self._zone: _Zone | None = None
        self._counts = _Counts()

    def __repr__(self) -> str:
        return f"CloudKitProvider(library_id={self.library_id!r})"

    # --- public API ---

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        """Return what changed since state; a full listing when state has no sync token."""

        started = self._clock()
        self._counts = _Counts()
        zone = self._ensure_token()
        sync_token = state.sync_token
        same_zone = (state.zone_name, state.zone_owner) == (zone.zone_name, zone.zone_owner)
        if sync_token and not same_zone:
            self._log(logging.INFO, "cloudkit zone changed library=%s", self.library_id)
            sync_token = None

        if sync_token:
            try:
                changes = self._changes(sync_token, allow_fallback=True)
                complete = False
            except _SyncTokenRejectedError:
                self._log(
                    logging.WARNING,
                    "cloudkit sync token rejected library=%s full listing",
                    self.library_id,
                )
                changes = self._changes(None, allow_fallback=False)
                complete = True
        else:
            changes = self._changes(None, allow_fallback=False)
            complete = True

        zone = self._require_zone()
        assets, removed = self._build(changes.records, complete=complete)
        counts = self._counts
        listing = ReferenceListing(
            assets=assets,
            removed=removed,
            complete=complete,
            state=ReferenceState(
                zone_name=zone.zone_name,
                zone_owner=zone.zone_owner,
                partition_host=zone.partition_host,
                sync_token=changes.sync_token,
            ),
            skipped_videos=counts.skipped_videos,
            skipped_live_video_parts=counts.skipped_live_video_parts,
            fingerprint_mismatches=counts.fingerprint_mismatches,
        )
        self._log(
            logging.INFO,
            "cloudkit listing library=%s complete=%s assets=%d removed=%d skipped_videos=%d "
            "live_video_parts=%d no_rendition=%d fingerprint_mismatches=%d requests=%d "
            "elapsed_ms=%d",
            self.library_id,
            complete,
            len(assets),
            len(removed),
            counts.skipped_videos,
            counts.skipped_live_video_parts,
            counts.no_rendition,
            counts.fingerprint_mismatches,
            counts.requests,
            round((self._clock() - started) * 1000),
        )
        return listing

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        """Return one display rendition's bytes, in memory (plan 2.4). Never written to disk.

        Looks the master up for a fresh signed URL and downloads the rendition listing would
        choose. A 410 gets one fresh lookup and one more download; a second 410, or a master
        no longer in the album, raises RenditionGone. rendition_checksum is part of the
        ReferenceProvider signature and is not used here.
        """

        if not provider_asset_id:
            raise ValueError("provider asset id must not be empty")
        started = self._clock()
        self._counts = _Counts()
        for attempt in (1, 2):
            rendition, url = self._rendition_url(provider_asset_id)
            response = self._download(url)
            if response.status == 200:
                body = response.body
                if len(body) > DOWNLOAD_MAX_BYTES:
                    raise self._error(ProviderUnavailable, "download", "over the size cap")
                if not body:
                    raise self._error(ProviderUnavailable, "download", "empty response")
                self._log(
                    logging.INFO,
                    "cloudkit fetch library=%s rendition=%s bytes=%d requests=%d elapsed_ms=%d",
                    self.library_id,
                    rendition,
                    len(body),
                    self._counts.requests,
                    round((self._clock() - started) * 1000),
                )
                return body
            if response.status != 410:
                self._raise_for_error("download", response, revoked_on_not_found=False)
            if attempt == 2:
                raise self._error(
                    RenditionGone, "download", "rendition gone after a fresh lookup", status=410
                )
            self._log(
                logging.INFO, "cloudkit download gone library=%s lookup again", self.library_id
            )
        raise AssertionError("unreachable")  # pragma: no cover

    def _count_request(self) -> None:
        self._counts.requests += 1
        if self._on_request is not None:
            self._on_request()

    # --- redaction ---

    def _redact(self, text: str) -> str:
        return redact_secrets(text, (self._link_token, self._anon_token))

    def _log(self, level: int, message: str, *args: object) -> None:
        if self._logger.isEnabledFor(level):
            self._logger.log(level, "%s", self._redact(message % args))

    def _error(
        self,
        cls: type[ReferenceProviderError],
        call: str,
        text: str,
        *,
        status: int | None = None,
        code: str | None = None,
    ) -> ReferenceProviderError:
        message = self._redact(f"cloudkit {call}: {text} (status={status}, code={code})")
        self._log(
            logging.WARNING,
            "cloudkit %s failed library=%s error=%s status=%s code=%s",
            call,
            self.library_id,
            cls.__name__,
            status,
            code,
        )
        return cls(message, status=status, server_error_code=code)

    def _throttled(
        self, call: str, retry_after: float, *, status: int | None, code: str | None
    ) -> Throttled:
        message = self._redact(
            f"cloudkit {call}: throttled, retry after {retry_after:.0f} s "
            f"(status={status}, code={code})"
        )
        self._log(
            logging.WARNING,
            "cloudkit %s throttled library=%s status=%s code=%s retry_after=%.0f",
            call,
            self.library_id,
            status,
            code,
            retry_after,
        )
        return Throttled(message, retry_after=retry_after, status=status, server_error_code=code)

    # --- anonymous token (C1) ---

    def _token_fresh(self) -> bool:
        if self._anon_token is None or self._zone is None:
            return False
        renew_after = min(TOKEN_RENEW_AFTER_SECONDS, 0.9 * self._token_ttl)
        return self._clock() - self._token_issued_at < renew_after

    def _ensure_token(self) -> _Zone:
        if not self._token_fresh():
            self._resolve()
        return self._require_zone()

    def _require_zone(self) -> _Zone:
        if self._zone is None:  # pragma: no cover - _resolve sets it or raises
            raise self._error(ProviderUnavailable, "resolve", "no zone")
        return self._zone

    def _resolve(self) -> None:
        query = urlencode(
            {
                "remapEnums": "true",
                "getCurrentSyncToken": "true",
                "sharing_url_key": self._link_token,
            }
        )
        url = f"https://{RESOLVE_HOST}{CONTAINER_PATH}/public/records/resolve?{query}"
        body = {"shortGUIDs": [{"value": self._link_token}]}
        response = self._send("resolve", url, body)
        if response.status != 200:
            self._raise_for_error("resolve", response, revoked_on_not_found=True)
        payload = self._parse("resolve", response)
        result = _first(payload.get("results"))
        if result is None:
            raise self._shape_error("resolve")
        code = _error_code(result.get("serverErrorCode"))
        if code is not None:
            self._raise_for_code("resolve", response, code, _retry_after(result, response))
        if result.get("requireAppleLogin") is True:
            raise self._error(LinkRevoked, "resolve", "album requires an Apple login")

        access = result.get("anonymousPublicAccess")
        zone_id = result.get("zoneID")
        if not isinstance(access, dict) or not isinstance(zone_id, dict):
            raise self._shape_error("resolve")
        token = _str(access.get("token"))
        partition = _str(access.get("databasePartition"))
        zone_name = _str(zone_id.get("zoneName"))
        zone_owner = _str(zone_id.get("ownerRecordName"))
        if token is None or partition is None or zone_name is None or zone_owner is None:
            raise self._shape_error("resolve")
        partition_url = partition if "://" in partition else f"https://{partition}"
        if not host_allowed(partition_url, (API_HOST_SUFFIX,)):
            raise self._error(ProviderUnavailable, "resolve", "partition host not allowed")
        partition_host = (urlsplit(partition_url).hostname or "").lower()

        ttl_ms = access.get("tokenTTL", result.get("tokenTTL"))
        ttl = DEFAULT_TOKEN_TTL_SECONDS
        if isinstance(ttl_ms, int | float) and not isinstance(ttl_ms, bool) and ttl_ms > 0:
            ttl = float(ttl_ms) / 1000.0

        self._anon_token = token
        self._token_issued_at = self._clock()
        self._token_ttl = ttl
        self._zone = _Zone(
            zone_id=dict(zone_id),
            zone_name=zone_name,
            zone_owner=zone_owner,
            partition_host=partition_host,
        )
        self._log(logging.DEBUG, "cloudkit resolved library=%s", self.library_id)

    # --- authorized calls (C2, C3) ---

    def _shared_url(self, zone: _Zone, operation: str) -> str:
        query = urlencode(
            {
                "remapEnums": "true",
                "getCurrentSyncToken": "true",
                "sharing_url_key": self._link_token,
                "publicAccessAuthToken": self._anon_token or "",
            }
        )
        return f"https://{zone.partition_host}{CONTAINER_PATH}/shared/{operation}?{query}"

    def _authorized_post(
        self, call: str, operation: str, build_body: Callable[[_Zone], JsonObject]
    ) -> tuple[HttpResponse, JsonObject]:
        """POST with the anonymous token; on 401, renew it once and retry once."""

        zone = self._ensure_token()
        for attempt in (1, 2):
            url = self._shared_url(zone, operation)
            if not host_allowed(url, (API_HOST_SUFFIX,)):  # pragma: no cover - checked at resolve
                raise self._error(ProviderUnavailable, call, "host not allowed")
            response = self._send(call, url, build_body(zone))
            if not _is_auth_failure(response):
                return response, (self._parse(call, response) if response.status == 200 else {})
            if attempt == 2:
                raise self._error(
                    TokenExpired,
                    call,
                    "anonymous token refused after renewal",
                    status=response.status,
                    code="AUTHENTICATION_FAILED",
                )
            self._log(logging.INFO, "cloudkit %s token renewal library=%s", call, self.library_id)
            previous = (zone.zone_name, zone.zone_owner)
            self._resolve()
            zone = self._require_zone()
            if (zone.zone_name, zone.zone_owner) != previous:
                raise self._error(ProviderUnavailable, call, "zone changed during the call")
        raise AssertionError("unreachable")  # pragma: no cover

    def _changes(self, sync_token: str | None, *, allow_fallback: bool) -> _Changes:
        """Run changes/zone (C2) until moreComing is false."""

        records: list[JsonObject] = []
        token = sync_token
        for _page in range(MAX_PAGES):
            sent_token = token

            def body(zone: _Zone, sent_token: str | None = sent_token) -> JsonObject:
                entry: JsonObject = {"zoneID": zone.zone_id, "resultsLimit": PAGE_RESULTS_LIMIT}
                if sent_token:
                    entry["syncToken"] = sent_token
                return {"zones": [entry]}

            response, payload = self._authorized_post("changes/zone", "changes/zone", body)
            if response.status != 200:
                code = _body_error_code(response)
                if sent_token and response.status == 400 and _token_rejected(code):
                    self._raise_rejected(allow_fallback, response, code)
                self._raise_for_error("changes/zone", response, revoked_on_not_found=False)
            zone_result = _first(payload.get("zones"))
            if zone_result is None:
                raise self._shape_error("changes/zone")
            code = _error_code(zone_result.get("serverErrorCode"))
            if code is not None:
                if sent_token and code in _SYNC_TOKEN_REJECTED_CODES:
                    self._raise_rejected(allow_fallback, response, code)
                self._raise_for_code(
                    "changes/zone", response, code, _retry_after(zone_result, response)
                )
            page_records = zone_result.get("records", [])
            next_token = _str(zone_result.get("syncToken"))
            if not isinstance(page_records, list) or next_token is None:
                raise self._shape_error("changes/zone")
            records.extend(r for r in page_records if isinstance(r, dict))
            token = next_token
            if zone_result.get("moreComing") is not True:
                return _Changes(records=records, sync_token=next_token)
        raise self._error(ProviderUnavailable, "changes/zone", "too many pages")

    def _raise_rejected(
        self, allow_fallback: bool, response: HttpResponse, code: str | None
    ) -> NoReturn:
        if allow_fallback:
            raise _SyncTokenRejectedError
        raise self._error(
            ProviderUnavailable,
            "changes/zone",
            "sync token rejected in a full listing",
            status=response.status,
            code=code,
        )

    def _lookup(self, record_names: list[str]) -> dict[str, JsonObject]:
        """Look up masters by record name (C3), in batches. Missing masters are left out."""

        found: dict[str, JsonObject] = {}
        for start in range(0, len(record_names), LOOKUP_BATCH_SIZE):
            batch = record_names[start : start + LOOKUP_BATCH_SIZE]

            def body(zone: _Zone, batch: list[str] = batch) -> JsonObject:
                return {
                    "records": [{"recordName": name} for name in batch],
                    "zoneID": zone.zone_id,
                }

            response, payload = self._authorized_post("records/lookup", "records/lookup", body)
            if response.status != 200:
                self._raise_for_error("records/lookup", response, revoked_on_not_found=False)
            records = payload.get("records")
            if not isinstance(records, list):
                raise self._shape_error("records/lookup")
            for record in records:
                if not isinstance(record, dict):
                    continue
                name = _str(record.get("recordName"))
                code = _error_code(record.get("serverErrorCode"))
                if code == "NOT_FOUND":
                    continue
                if code is not None:
                    self._raise_for_code(
                        "records/lookup", response, code, _retry_after(record, response)
                    )
                if (
                    name is not None
                    and record.get("recordType") == "CPLMaster"
                    and record.get("deleted") is not True
                    and not _flagged_removed(record)
                ):
                    found[name] = record
        return found

    def _rendition_url(self, provider_asset_id: str) -> tuple[str, str]:
        """Look up one master (C3); return its rendition name and fresh download URL."""

        def body(zone: _Zone) -> JsonObject:
            return {"records": [{"recordName": provider_asset_id}], "zoneID": zone.zone_id}

        response, payload = self._authorized_post("records/lookup", "records/lookup", body)
        if response.status != 200:
            self._raise_for_error("records/lookup", response, revoked_on_not_found=False)
        records = payload.get("records")
        if not isinstance(records, list):
            raise self._shape_error("records/lookup")
        matches = [r for r in records if isinstance(r, dict)]
        record = next((r for r in matches if r.get("recordName") == provider_asset_id), None)
        if record is None and len(matches) == 1:
            record = matches[0]
        if record is None:
            raise self._shape_error("records/lookup")
        code = _error_code(record.get("serverErrorCode"))
        if code == "NOT_FOUND" or record.get("deleted") is True or _flagged_removed(record):
            raise self._error(RenditionGone, "records/lookup", "photo not in the album", code=code)
        if code is not None:
            self._raise_for_code("records/lookup", response, code, _retry_after(record, response))
        if record.get("recordType") != "CPLMaster":
            raise self._shape_error("records/lookup")
        fields = _fields(record)
        rendition = _rendition(fields)
        if rendition is None:
            raise self._error(RenditionGone, "records/lookup", "no display rendition")
        asset = _value(fields, f"{rendition.name}Res")
        url = _str(asset.get("downloadURL")) if isinstance(asset, dict) else None
        if url is None or DOWNLOAD_PLACEHOLDER not in url:
            raise self._shape_error("records/lookup")
        return rendition.name, url.replace(DOWNLOAD_PLACEHOLDER, DOWNLOAD_FILE_NAME)

    def _download(self, url: str) -> HttpResponse:
        """GET a signed URL (C4) with no credentials, only from the CDN host."""

        if not host_allowed(url, (DOWNLOAD_HOST_SUFFIX,)):
            raise self._error(ProviderUnavailable, "download", "download host not allowed")
        request = HttpRequest(
            method="GET",
            url=url,
            headers={"user-agent": "frameflow"},
            max_bytes=DOWNLOAD_MAX_BYTES,
        )
        self._count_request()
        failure: str | None = None
        response: HttpResponse | None = None
        started = self._clock()
        try:
            response = self._download_transport(request)
        except TransportError as exc:
            failure = _download_failure(str(exc))
        except TimeoutError:
            failure = "timeout"
        except OSError:
            failure = "network error"
        if response is None:
            raise self._error(ProviderUnavailable, "download", failure or "network error")
        self._log(
            logging.DEBUG,
            "cloudkit download library=%s status=%d elapsed_ms=%d",
            self.library_id,
            response.status,
            round((self._clock() - started) * 1000),
        )
        return response

    # --- HTTP plumbing and error mapping ---

    def _send(self, call: str, url: str, body: JsonObject) -> HttpResponse:
        request = HttpRequest(
            method="POST",
            url=url,
            headers={"content-type": "text/plain", "user-agent": "frameflow"},
            body=json.dumps(body).encode(),
        )
        self._count_request()
        failure: str | None = None
        response: HttpResponse | None = None
        started = self._clock()
        try:
            response = self._transport(request)
        except TransportError as exc:
            failure = "timeout" if str(exc) == "timeout" else "network error"
        except TimeoutError:
            failure = "timeout"
        except OSError:
            failure = "network error"
        if response is None:
            raise self._error(ProviderUnavailable, call, failure or "network error")
        self._log(
            logging.DEBUG,
            "cloudkit %s library=%s status=%d elapsed_ms=%d",
            call,
            self.library_id,
            response.status,
            round((self._clock() - started) * 1000),
        )
        return response

    def _parse(self, call: str, response: HttpResponse) -> JsonObject:
        payload: object = None
        try:
            payload = json.loads(response.body)
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise self._shape_error(call)
        return payload

    def _shape_error(self, call: str) -> ReferenceProviderError:
        return self._error(ProviderUnavailable, call, "unexpected response shape")

    def _raise_for_error(
        self, call: str, response: HttpResponse, *, revoked_on_not_found: bool
    ) -> NoReturn:
        """Map a non-200 response to a typed error (plan section 2.5)."""

        body = _json_or_none(response.body)
        code = _error_code(body.get("serverErrorCode")) if body else None
        reason = body.get("reason") if body else None
        if isinstance(reason, str):
            # Redact before truncating, so a secret cut in half cannot slip past.
            self._log(logging.DEBUG, "cloudkit %s reason=%s", call, self._redact(reason)[:200])
        retry_after = _retry_after(body or {}, response)
        if code is not None:
            self._raise_for_code(
                call, response, code, retry_after, revoked_on_not_found=revoked_on_not_found
            )
        status = response.status
        if status == 429:
            raise self._throttled(
                call, retry_after or DEFAULT_RETRY_AFTER_SECONDS, status=status, code=None
            )
        if status == 503 and retry_after is not None:
            raise self._throttled(call, retry_after, status=status, code=None)
        if revoked_on_not_found and status in (403, 404):
            raise self._error(LinkRevoked, call, "link not found", status=status)
        raise self._error(ProviderUnavailable, call, "request failed", status=status)

    def _raise_for_code(
        self,
        call: str,
        response: HttpResponse,
        code: str,
        retry_after: float | None,
        *,
        revoked_on_not_found: bool | None = None,
    ) -> NoReturn:
        status = response.status
        revoked = call == "resolve" if revoked_on_not_found is None else revoked_on_not_found
        if code == "THROTTLED" or status == 429:
            raise self._throttled(
                call, retry_after or DEFAULT_RETRY_AFTER_SECONDS, status=status, code=code
            )
        if (code == "TRY_AGAIN_LATER" or status == 503) and retry_after is not None:
            raise self._throttled(call, retry_after, status=status, code=code)
        if revoked and code in _REVOKED_CODES:
            raise self._error(LinkRevoked, call, "link not found", status=status, code=code)
        if call == "changes/zone" and code == "ZONE_NOT_FOUND":
            raise self._error(LinkRevoked, call, "album zone not found", status=status, code=code)
        raise self._error(ProviderUnavailable, call, "request failed", status=status, code=code)

    # --- building the listing ---

    def _build(
        self, records: list[JsonObject], *, complete: bool
    ) -> tuple[tuple[ReferenceAsset, ...], frozenset[str]]:
        masters: dict[str, JsonObject] = {}
        entries: dict[str, list[JsonObject]] = {}
        deleted: set[str] = set()
        for record in records:
            name = _str(record.get("recordName"))
            if name is None:
                continue
            if record.get("deleted") is True or _flagged_removed(record):
                deleted.add(name)
                continue
            record_type = record.get("recordType")
            if record_type == "CPLMaster":
                masters[name] = record
            elif record_type == "CPLAsset":
                master_name = _reference_name(record, "masterRef")
                if master_name is not None:
                    entries.setdefault(master_name, []).append(record)

        if complete:
            emit = [name for name in masters if name in entries]
        else:
            missing = sorted(name for name in entries if name not in masters)
            if missing:
                masters.update(self._lookup(missing))
            emit = list(masters)

        assets: list[ReferenceAsset] = []
        for name in sorted(emit):
            if name not in masters:
                continue
            asset = self._asset(name, masters[name], _earliest_entry(entries.get(name)))
            if asset is not None:
                assets.append(asset)

        # D4: a deleted master is a removal; a deleted entry (UUID name) alone is not.
        removed = frozenset(name for name in deleted if not _UUID.match(name))
        return tuple(assets), removed

    def _asset(
        self, name: str, master: JsonObject, entry: JsonObject | None
    ) -> ReferenceAsset | None:
        fields = _fields(master)
        original_type = _str(_value(fields, "resOriginalFileType"))
        item_type = _value(fields, "itemType")
        if original_type in VIDEO_TYPES or item_type in VIDEO_TYPES:
            self._counts.skipped_videos += 1
            return None
        width = _int_value(fields, "resOriginalWidth")
        height = _int_value(fields, "resOriginalHeight")
        change_tag = _str(master.get("recordChangeTag"))
        if original_type is None or width is None or height is None or change_tag is None:
            raise self._shape_error("changes/zone")
        rendition = _rendition(fields)
        if rendition is None:
            self._counts.no_rendition += 1
            return None
        if any(_VIDEO_COMPLEMENT_MARKER in key for key in fields):
            self._counts.skipped_live_video_parts += 1
        fingerprint = _value(fields, "resOriginalFingerprint")
        if isinstance(fingerprint, str) and fingerprint != name:
            self._counts.fingerprint_mismatches += 1

        taken_at = added_at = None
        orientation = None
        if entry is not None:
            sources = (_fields(entry), fields)
            taken_at = _first_date(sources, ("originalCreationDate", "assetDate"))
            added_at = _first_date(sources, ("addedDate",))
            orientation = _first_int(sources, ("orientation", "originalOrientation"))
        return ReferenceAsset(
            provider_asset_id=name,
            original_type=original_type,
            width=width,
            height=height,
            rendition=rendition,
            change_tag=change_tag,
            taken_at=taken_at,
            added_at=added_at,
            orientation=orientation,
        )


# --- pure helpers ----------------------------------------------------------------------


def _str(value: object) -> str | None:
    """value if it is a non-empty string, else None."""

    return value if isinstance(value, str) and value else None


def _download_failure(text: str) -> str:
    """Fixed text for a download TransportError; its own text is never passed on."""

    for known, failure in (
        ("timeout", "timeout"),
        ("response too large", "over the size cap"),
        ("redirect refused", "download host not allowed"),
    ):
        if text.startswith(known):
            return failure
    return "network error"


def _first(value: object) -> JsonObject | None:
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0]
    return None


def _json_or_none(body: bytes) -> JsonObject | None:
    try:
        payload = json.loads(body)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _error_code(value: object) -> str | None:
    """Return a serverErrorCode only if it looks like one, so no free text is echoed."""

    if isinstance(value, str) and _ERROR_CODE.match(value):
        return value
    return None


def _body_error_code(response: HttpResponse) -> str | None:
    body = _json_or_none(response.body)
    return _error_code(body.get("serverErrorCode")) if body else None


def _token_rejected(code: str | None) -> bool:
    return code is None or code in _SYNC_TOKEN_REJECTED_CODES


def _is_auth_failure(response: HttpResponse) -> bool:
    if response.status == 401:
        return True
    if response.status == 200:
        return False
    return _body_error_code(response) == "AUTHENTICATION_FAILED"


def _positive_seconds(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    seconds = float(value)
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _retry_after(body: Mapping[str, Any], response: HttpResponse) -> float | None:
    """retryAfter (seconds) from the body, else the Retry-After header (seconds or a date)."""

    from_body = _positive_seconds(body.get("retryAfter"))
    if from_body is not None:
        return from_body
    header = response.headers.get("retry-after")
    if header is None:
        return None
    header = header.strip()
    try:
        return _positive_seconds(float(header))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return _positive_seconds((when - datetime.now(UTC)).total_seconds())


def _fields(record: JsonObject) -> JsonObject:
    fields = record.get("fields")
    return fields if isinstance(fields, dict) else {}


def _value(fields: JsonObject, name: str) -> Any:
    wrapper = fields.get(name)
    return wrapper.get("value") if isinstance(wrapper, dict) else None


def _int_value(fields: JsonObject, name: str) -> int | None:
    value = _value(fields, name)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _flagged_removed(record: JsonObject) -> bool:
    """True when Apple kept the record but flagged it removed from the album.

    Seen 2026-12-12 (RM5c check): a photo removed from a shared album stays in a full
    listing as a live CPLMaster and CPLAsset with isDeleted=1 and isExpunged=1.
    """
    fields = _fields(record)
    return any(_int_value(fields, name) for name in ("isDeleted", "isExpunged"))


def _reference_name(record: JsonObject, field_name: str) -> str | None:
    value = _value(_fields(record), field_name)
    return _str(value.get("recordName")) if isinstance(value, dict) else None


def _timestamp(value: object) -> datetime | None:
    """CloudKit TIMESTAMP values are milliseconds since the epoch."""

    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _first_date(sources: tuple[JsonObject, ...], names: tuple[str, ...]) -> datetime | None:
    """The first date found, reading each record (entry first) for each name in order."""

    for fields in sources:
        for name in names:
            parsed = _timestamp(_value(fields, name))
            if parsed is not None:
                return parsed
    return None


def _first_int(sources: tuple[JsonObject, ...], names: tuple[str, ...]) -> int | None:
    for fields in sources:
        for name in names:
            value = _int_value(fields, name)
            if value is not None:
                return value
    return None


def _earliest_entry(entries: list[JsonObject] | None) -> JsonObject | None:
    """Several entries for one master: the earliest addedDate wins, then the lowest name."""

    if not entries:
        return None

    def key(entry: JsonObject) -> tuple[float, str]:
        added = _value(_fields(entry), "addedDate")
        when = (
            float(added)
            if isinstance(added, int | float) and not isinstance(added, bool)
            else math.inf
        )
        return when, str(entry.get("recordName", ""))

    return min(entries, key=key)


def _rendition(fields: JsonObject) -> RenditionRef | None:
    """resJPEGMed, else resJPEGLarge, else resOriginal. Only the URL-free parts are kept."""

    for name in RENDITION_ORDER:
        asset = _value(fields, f"{name}Res")
        if not isinstance(asset, dict):
            continue
        checksum = _str(asset.get("fileChecksum"))
        size = asset.get("size")
        width = _int_value(fields, f"{name}Width")
        height = _int_value(fields, f"{name}Height")
        if (
            checksum is not None
            and isinstance(size, int)
            and not isinstance(size, bool)
            and width is not None
            and height is not None
        ):
            return RenditionRef(name=name, checksum=checksum, size=size, width=width, height=height)
    return None
