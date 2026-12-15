"""Legacy shared album reference provider ("ss", "Public Website" shared album links).

ADR-0013 ("Legacy provider `ss`") and ADR-0014. The album is listed with `webstream`; a
display rendition is fetched with `webasseturls` and one signed download URL, in memory.
Originals are never stored. The link token, signed URLs and response bodies never reach a
log line, an exception message or a returned object. The album name, people's names and
captions in a listing are never read.
"""

from __future__ import annotations

import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

from frameflow.infrastructure.logging import redact_secrets

from .cloudkit import (
    DEFAULT_RETRY_AFTER_SECONDS,
    DOWNLOAD_HOST_SUFFIX,
    DOWNLOAD_MAX_BYTES,
    REQUEST_TIMEOUT_SECONDS,
    HttpRequest,
    HttpResponse,
    Transport,
    TransportError,
    UrllibTransport,
    host_allowed,
)
from .models import ReferenceAsset, ReferenceListing, ReferenceState, RenditionRef
from .protocols import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceProviderError,
    RenditionGone,
    Throttled,
)

LOGGER_NAME = "frameflow.providers.sharedstreams"

# webstream only: a full listing of one real album took longer than REQUEST_TIMEOUT_SECONDS
# (manual check, 2026-12-15). webasseturls and downloads keep REQUEST_TIMEOUT_SECONDS.
LISTING_TIMEOUT_SECONDS = 60.0
DISPLAY_LONG_EDGE = 1920  # displays fit 1920 px
ORIGINAL_TYPE = "public.jpeg"  # derivatives are JPEG; the value only labels the row
VIDEO_TYPE = "video"

MOVED_STATUS = 330
MOVED_HOST_FIELD = "X-Apple-MMe-Host"
# What webstream answered for a token that names no album (manual check, 2026-12-15). It is a
# stand-in for a turned-off link, which could not be tested (ADR-0013).
REVOKED_STATUS = 404
_URL_GONE_STATUSES = frozenset({403, 404, 410})  # an expired or removed download URL

# The whole link fragment is the token, underscore included. No fixed length is assumed.
_TOKEN = re.compile(r"[A-Za-z][0-9A-Za-z_]{9,127}")
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_PARTITION_HOST = re.compile(r"p[0-9]{1,3}-sharedstreams\.icloud\.com")

JsonObject = dict[str, Any]


@dataclass(slots=True)
class _Counts:
    skipped_videos: int = 0
    unusable: int = 0  # no photoGuid, or no derivative that fits the choice rule
    requests: int = 0


class SharedStreamsProvider:
    """The "ss" reference provider for one library."""

    provider: str = "ss"

    def __init__(
        self,
        library_id: str,
        link_token: str,
        *,
        partition_host: str | None = None,
        transport: Transport | None = None,
        download_transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_request: Callable[[], None] | None = None,
    ) -> None:
        """partition_host is the host a stored listing used; without it the host is computed.

        transport carries the API calls; download_transport the rendition GETs. By default
        each is its own UrllibTransport, and the download one follows redirects only to the
        CDN host. A given transport is used for downloads too unless download_transport is
        also given (tests script both through one fake).

        on_request is called once for every HTTP request made (API calls, a followed
        partition move and downloads), so a caller can keep a request budget.

        Raises ValueError, with fixed text, for a token that does not fit the token rule.
        """

        token = link_token.strip() if link_token else ""
        computed = computed_partition_host(token)
        if computed is None:
            raise ValueError("link token is not a legacy shared album token")
        self.library_id = library_id
        self._link_token = token
        self._host = _partition_host(partition_host) or computed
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
        self._counts = _Counts()
        self._moved = False  # one partition move is followed per public call

    def __repr__(self) -> str:
        return f"SharedStreamsProvider(library_id={self.library_id!r})"

    # --- public API ---

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        """Return the album's photos, or an empty incomplete listing if nothing changed.

        With a stored streamCtag (state.sync_token) the first request sends it. An answer
        with no photos and the same streamCtag means "unchanged": the listing is empty and
        incomplete, so nothing is removed. Every other answer falls back to a full listing
        (streamCtag null, complete=True); "removed" only ever comes from that one.

        LinkRevoked is raised only here, only for the full listing, and only when the answer
        came from the host state.partition_host names (a host an earlier listing confirmed).
        """

        started = self._clock()
        self._counts = _Counts()
        self._moved = False
        confirmed = _partition_host(state.partition_host)
        if confirmed is not None:
            self._host = confirmed

        ctag = state.sync_token
        if ctag and self._unchanged(ctag):
            self._log_listing(False, 0, started)
            return ReferenceListing(
                assets=(),
                removed=frozenset(),
                complete=False,
                state=replace(state, partition_host=self._host),
                skipped_videos=0,
                skipped_live_video_parts=0,
                fingerprint_mismatches=0,
            )

        response = self._post("webstream", {"streamCtag": None}, timeout=LISTING_TIMEOUT_SECONDS)
        if response.status != 200:
            revocable = confirmed is not None and self._host == confirmed and not self._moved
            raise self._status_error("webstream", response, revocable=revocable)
        body = _json_object(response.body)
        entries = body.get("photos") if body is not None else None
        if body is None or not isinstance(entries, list):
            raise self._shape_error("webstream")
        assets = tuple(asset for asset in map(self._asset, entries) if asset is not None)
        listing = ReferenceListing(
            assets=assets,
            removed=frozenset(),
            complete=True,
            state=ReferenceState(
                partition_host=self._host, sync_token=_str(body.get("streamCtag"))
            ),
            skipped_videos=self._counts.skipped_videos,
            skipped_live_video_parts=0,
            fingerprint_mismatches=0,
        )
        self._log_listing(True, len(assets), started)
        return listing

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        """Return one display rendition's bytes, in memory. Never written to disk.

        rendition_checksum (stored at the last listing) names the rendition, so the album is
        never listed here. One webasseturls call gives a fresh signed URL, then one download.
        A download answering 403, 404 or 410 gets one fresh webasseturls and one more
        download; a second such answer, or a checksum the album no longer lists for this
        photo, raises RenditionGone. LinkRevoked is never raised here.
        """

        if not provider_asset_id:
            raise ValueError("provider asset id must not be empty")
        if not rendition_checksum:
            raise ValueError("rendition checksum must not be empty")
        started = self._clock()
        self._counts = _Counts()
        self._moved = False
        for attempt in (1, 2):
            response = self._download(self._asset_url(provider_asset_id, rendition_checksum))
            if response.status == 200:
                body = response.body
                if len(body) > DOWNLOAD_MAX_BYTES:
                    raise self._error(ProviderUnavailable, "download", "over the size cap")
                if not body:
                    raise self._error(ProviderUnavailable, "download", "empty response")
                self._log(
                    logging.INFO,
                    "sharedstreams fetch library=%s bytes=%d requests=%d elapsed_ms=%d",
                    self.library_id,
                    len(body),
                    self._counts.requests,
                    round((self._clock() - started) * 1000),
                )
                return body
            if response.status not in _URL_GONE_STATUSES:
                raise self._status_error("download", response, revocable=False)
            if attempt == 2:
                raise self._error(
                    RenditionGone,
                    "download",
                    "rendition gone after a fresh lookup",
                    status=response.status,
                )
            self._log(
                logging.INFO, "sharedstreams download gone library=%s lookup again", self.library_id
            )
        raise AssertionError("unreachable")  # pragma: no cover

    # --- listing ---

    def _unchanged(self, ctag: str) -> bool:
        """Ask with the stored streamCtag. True only for no photos and the same streamCtag.

        Throttling, a server error and a network failure are raised: a heavier request must
        not follow them. Any other answer returns False, so the full listing decides.
        """

        response = self._post("webstream", {"streamCtag": ctag}, timeout=LISTING_TIMEOUT_SECONDS)
        if response.status == 200:
            body = _json_object(response.body)
            if body is None:
                return False
            return body.get("photos") == [] and body.get("streamCtag") == ctag
        if response.status == 429 or response.status >= 500:
            raise self._status_error("webstream", response, revocable=False)
        return False

    def _asset(self, entry: object) -> ReferenceAsset | None:
        """Build one asset from the named fields of a listing entry; nothing else is read."""

        if not isinstance(entry, dict):
            self._counts.unusable += 1
            return None
        if entry.get("mediaAssetType") == VIDEO_TYPE:
            self._counts.skipped_videos += 1
            return None
        guid = _str(entry.get("photoGuid"))
        rendition = _choose(entry.get("derivatives"))
        if guid is None or rendition is None:
            self._counts.unusable += 1
            return None
        return ReferenceAsset(
            provider_asset_id=guid,
            original_type=ORIGINAL_TYPE,
            width=rendition.width,
            height=rendition.height,
            rendition=rendition,
            change_tag=rendition.checksum,
            taken_at=_date(entry.get("dateCreated")),
            added_at=_date(entry.get("batchDateCreated")),
            orientation=None,
        )

    def _log_listing(self, complete: bool, assets: int, started: float) -> None:
        self._log(
            logging.INFO,
            "sharedstreams listing library=%s complete=%s assets=%d skipped_videos=%d "
            "unusable=%d requests=%d elapsed_ms=%d",
            self.library_id,
            complete,
            assets,
            self._counts.skipped_videos,
            self._counts.unusable,
            self._counts.requests,
            round((self._clock() - started) * 1000),
        )

    # --- fetch ---

    def _asset_url(self, provider_asset_id: str, checksum: str) -> str:
        """Return a fresh signed download URL. It is used once and never kept or logged."""

        response = self._post("webasseturls", {"photoGuids": [provider_asset_id]})
        if response.status != 200:
            raise self._status_error("webasseturls", response, revocable=False)
        body = _json_object(response.body)
        items = body.get("items") if body is not None else None
        if not isinstance(items, dict):
            raise self._shape_error("webasseturls")
        item = items.get(checksum)
        if item is None:
            raise self._error(
                RenditionGone, "webasseturls", "rendition not listed for this photo", status=200
            )
        location = _str(item.get("url_location")) if isinstance(item, dict) else None
        path = _str(item.get("url_path")) if isinstance(item, dict) else None
        if location is None or path is None or not path.startswith("/"):
            raise self._shape_error("webasseturls")
        # Always https, whatever scheme the answer names. _download checks the host.
        return f"https://{location}{path}"

    def _download(self, url: str) -> HttpResponse:
        """GET a signed URL with no credentials, only from the CDN host."""

        if not host_allowed(url, (DOWNLOAD_HOST_SUFFIX,)):
            raise self._error(ProviderUnavailable, "download", "download host not allowed")
        request = HttpRequest(
            method="GET",
            url=url,
            headers={"user-agent": "frameflow"},
            max_bytes=DOWNLOAD_MAX_BYTES,
        )
        return self._call("download", self._download_transport, request)

    # --- HTTP plumbing and error mapping ---

    def _post(
        self, call: str, body: JsonObject, *, timeout: float = REQUEST_TIMEOUT_SECONDS
    ) -> HttpResponse:
        """POST one API call, following at most one partition move (330) per public call."""

        response = self._send(call, body, timeout)
        if response.status != MOVED_STATUS:
            return response
        moved = _json_object(response.body)
        host = _partition_host(moved.get(MOVED_HOST_FIELD)) if moved is not None else None
        if host is None:
            raise self._error(
                ProviderUnavailable,
                call,
                "partition move without a valid host",
                status=MOVED_STATUS,
            )
        if self._moved:
            raise self._error(
                ProviderUnavailable, call, "partition moved more than once", status=MOVED_STATUS
            )
        self._moved = True
        self._host = host
        self._log(
            logging.INFO, "sharedstreams %s moved library=%s following once", call, self.library_id
        )
        response = self._send(call, body, timeout)
        if response.status == MOVED_STATUS:
            raise self._error(
                ProviderUnavailable, call, "partition moved more than once", status=MOVED_STATUS
            )
        return response

    def _send(self, call: str, body: JsonObject, timeout: float) -> HttpResponse:
        request = HttpRequest(
            method="POST",
            url=f"https://{self._host}/{self._link_token}/sharedstreams/{call}",
            headers={"content-type": "text/plain", "user-agent": "frameflow"},
            body=json.dumps(body).encode(),
            timeout=timeout,
        )
        return self._call(call, self._transport, request)

    def _call(self, call: str, transport: Transport, request: HttpRequest) -> HttpResponse:
        self._counts.requests += 1
        if self._on_request is not None:
            self._on_request()
        failure: str | None = None
        response: HttpResponse | None = None
        started = self._clock()
        try:
            response = transport(request)
        except TransportError as exc:
            failure = _transport_failure(str(exc))
        except TimeoutError:
            failure = "timeout"
        except OSError:
            failure = "network error"
        if response is None:
            raise self._error(ProviderUnavailable, call, failure or "network error")
        self._log(
            logging.DEBUG,
            "sharedstreams %s library=%s status=%d bytes=%d elapsed_ms=%d",
            call,
            self.library_id,
            response.status,
            len(response.body),
            round((self._clock() - started) * 1000),
        )
        return response

    def _status_error(
        self, call: str, response: HttpResponse, *, revocable: bool
    ) -> ReferenceProviderError:
        """Map a status other than 200 (and other than a followed 330) to an error."""

        status = response.status
        retry_after = _retry_after(response)
        if status == 429 or (status == 503 and retry_after is not None):
            seconds = retry_after if retry_after is not None else DEFAULT_RETRY_AFTER_SECONDS
            message = f"sharedstreams {call}: throttled, retry after {seconds:.0f} s"
            self._log(
                logging.WARNING,
                "sharedstreams %s throttled library=%s status=%s retry_after=%.0f",
                call,
                self.library_id,
                status,
                seconds,
            )
            return Throttled(
                self._redact(f"{message} (status={status})"), retry_after=seconds, status=status
            )
        if revocable and status == REVOKED_STATUS:
            return self._error(
                LinkRevoked, call, "album not found at its known host", status=status
            )
        text = "server error" if status >= 500 else "request refused"
        return self._error(ProviderUnavailable, call, text, status=status)

    def _shape_error(self, call: str) -> ReferenceProviderError:
        return self._error(ProviderUnavailable, call, "unexpected response shape")

    def _error(
        self,
        cls: type[ReferenceProviderError],
        call: str,
        text: str,
        *,
        status: int | None = None,
    ) -> ReferenceProviderError:
        self._log(
            logging.WARNING,
            "sharedstreams %s failed library=%s error=%s status=%s",
            call,
            self.library_id,
            cls.__name__,
            status,
        )
        return cls(self._redact(f"sharedstreams {call}: {text} (status={status})"), status=status)

    # --- redaction ---

    def _redact(self, text: str) -> str:
        return redact_secrets(text, (self._link_token,))

    def _log(self, level: int, message: str, *args: object) -> None:
        if self._logger.isEnabledFor(level):
            self._logger.log(level, "%s", self._redact(message % args))


def computed_partition_host(token: str) -> str | None:
    """Return the partition host a legacy album token names, or None for a token to refuse.

    The token must fit the token rule. A first character "A" takes the partition from the
    second character; any other takes it from characters 2 and 3. Those characters are
    base62 digits; an underscore there is a token to refuse.
    """

    if not _TOKEN.fullmatch(token):
        return None
    partition = 0
    for digit in token[1] if token[0] == "A" else token[1:3]:
        value = _BASE62.find(digit)
        if value < 0:
            return None
        partition = partition * 62 + value
    return f"p{partition:02d}-sharedstreams.icloud.com"


def _partition_host(value: object) -> str | None:
    """value, lower-cased, if it is a sharedstreams partition host and nothing else."""

    if not isinstance(value, str):
        return None
    host = value.strip().lower()
    return host if _PARTITION_HOST.fullmatch(host) else None


def _str(value: object) -> str | None:
    """value if it is a non-empty string, else None."""

    return value if isinstance(value, str) and value else None


def _int(value: object) -> int | None:
    """A positive int from an int or a string of digits (the API sends sizes as strings)."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value) or None
    return None


def _date(value: object) -> datetime | None:
    """An aware datetime from an ISO 8601 string; None for anything else."""

    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _json_object(body: bytes) -> JsonObject | None:
    """The body as a JSON object, or None if it is anything else."""

    try:
        payload = json.loads(body)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _choose(derivatives: object) -> RenditionRef | None:
    """The smallest derivative whose long edge is >= 1920, else the largest; None if none fit.

    Only keys made of digits count, and only with a checksum and positive width and height.
    """

    if not isinstance(derivatives, dict):
        return None
    usable: list[RenditionRef] = []
    for key, value in derivatives.items():
        if not isinstance(key, str) or not (key.isascii() and key.isdigit()):
            continue
        if not isinstance(value, dict):
            continue
        checksum = _str(value.get("checksum"))
        width = _int(value.get("width"))
        height = _int(value.get("height"))
        if checksum is None or width is None or height is None:
            continue
        usable.append(
            RenditionRef(
                name=key,
                checksum=checksum,
                size=_int(value.get("fileSize")) or 0,
                width=width,
                height=height,
            )
        )
    if not usable:
        return None

    def long_edge(rendition: RenditionRef) -> int:
        return max(rendition.width, rendition.height)

    big_enough = [rendition for rendition in usable if long_edge(rendition) >= DISPLAY_LONG_EDGE]
    if big_enough:
        return min(big_enough, key=long_edge)
    return max(usable, key=long_edge)


def _transport_failure(text: str) -> str:
    """Fixed text for a TransportError; its own text is never passed on."""

    for known, failure in (
        ("timeout", "timeout"),
        ("response too large", "over the size cap"),
        ("redirect refused", "redirect refused"),
    ):
        if text.startswith(known):
            return failure
    return "network error"


def _retry_after(response: HttpResponse) -> float | None:
    """Seconds from the Retry-After header (a number or an HTTP date); None if absent or bad."""

    header = response.headers.get("retry-after")
    if header is None:
        return None
    header = header.strip()
    seconds: float | None
    try:
        seconds = float(header)
    except ValueError:
        try:
            when = parsedate_to_datetime(header)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return seconds if math.isfinite(seconds) and seconds > 0 else None
