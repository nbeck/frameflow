"""Manual check of the legacy iCloud shared album API against a real album (SSa, #157).

Run by hand only; never by CI, pytest or an agent:

    uv run python scripts/sharedstreams_manual_check.py
    uv run python scripts/sharedstreams_manual_check.py --probe-unknown-token

It reads the album link at a hidden prompt (or from stdin when stdin is not a terminal) and
refuses any argument except --probe-unknown-token. It writes no file.

It lists the album three times (twice with a null streamCtag, once with the returned one),
asks for one photo's asset URLs and downloads one derivative. The bytes are counted and
dropped. With --probe-unknown-token it also sends one listing request for a random token of
the same shape, to see what a link that belongs to no album answers.

It prints counts, yes/no answers, numbers and derivative size keys only. It never prints a
name, caption, guid, checksum, host, URL, the token or any response text. On error it prints
the error class and the HTTP status. Photo counts and derivative figures cover entries that
are not videos.
"""

from __future__ import annotations

import getpass
import json
import re
import secrets
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

from PIL import Image

from frameflow.providers.cloudkit import (
    DOWNLOAD_HOST_SUFFIX,
    DOWNLOAD_MAX_BYTES,
    HttpRequest,
    HttpResponse,
    Transport,
    TransportError,
    UrllibTransport,
    host_allowed,
)

PROBE_FLAG = "--probe-unknown-token"
LINK_HOSTS = ("www.icloud.com", "icloud.com")
LINK_PATHS = ("/sharedalbum", "/sharedalbum/")
MAX_LINK_LENGTH = 2048
# The whole link fragment is the token, underscore included; no fixed length is assumed.
TOKEN = re.compile(r"[A-Za-z][0-9A-Za-z_]{9,127}")
BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
PARTITION_HOST = re.compile(r"p[0-9]{1,3}-sharedstreams\.icloud\.com")
MOVED_STATUS = 330
MOVED_HOST_FIELD = "X-Apple-MMe-Host"
PRINTABLE_KEY = re.compile(r"[A-Za-z0-9_]{1,16}")
OTHER_KEY = "other"
VIDEO_TYPE = "video"
VIDEO_STYLE_KEY = re.compile(r"[0-9]+p")
DISPLAY_LONG_EDGE = 1920
LISTING_TIMEOUT_SECONDS = 60.0  # long, so a slow listing is measured instead of cut off
EXIF_ORIENTATION = 0x0112
RATE_HEADER = re.compile(r"^retry-after$|rate-?limit", re.IGNORECASE)
REQUEST_HEADERS = {"content-type": "text/plain", "user-agent": "frameflow"}


class CheckError(Exception):
    """A step could not go on. Only the class name and status are ever printed."""

    def __init__(self, status: int = 0) -> None:
        super().__init__()
        self.status = status


class SecondRedirectError(CheckError):
    """The album answered 330 again after one follow."""


class RedirectHostRefusedError(CheckError):
    """A 330 named no host, or one outside the sharedstreams pattern."""


class DownloadHostRefusedError(CheckError):
    """The asset URL was not https on an allowed download host."""


class AssetUrlMissingError(CheckError):
    """The asset URL answer had no usable entry for the chosen derivative."""


def yes(value: bool) -> str:
    return "yes" if value else "no"


def parse_link(text: str) -> str | None:
    """Return the album token from a legacy link, or None. Narrowest accepted form only."""

    if not text or len(text) > MAX_LINK_LENGTH:
        return None
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or port is not None or parts.query:
        return None
    if (parts.hostname or "").lower() not in LINK_HOSTS or parts.path not in LINK_PATHS:
        return None
    token = parts.fragment
    if not TOKEN.fullmatch(token) or "_" in partition_digits(token):
        return None
    return token


def partition_digits(token: str) -> str:
    """The token's partition characters: one after a first "A", otherwise two."""

    return token[1] if token[0] == "A" else token[1:3]


def computed_host(token: str) -> str:
    """The partition host worked out from the token's base62 partition characters."""

    partition = 0
    for digit in partition_digits(token):
        partition = partition * 62 + BASE62.index(digit)
    return f"p{partition:02d}-sharedstreams.icloud.com"


def unknown_token(token: str) -> str:
    """A random token with the real one's length and partition prefix. Never printed."""

    keep = token[:3]
    return keep + "".join(secrets.choice(BASE62) for _ in range(len(token) - len(keep)))


def _obj(value: object) -> dict[str, Any] | None:
    return value if isinstance(value, dict) else None


def _json(body: bytes) -> dict[str, Any] | None:
    try:
        return _obj(json.loads(body))
    except ValueError:
        return None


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
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _label(key: str) -> str:
    return key if PRINTABLE_KEY.fullmatch(key) else OTHER_KEY


@dataclass(frozen=True)
class Derivative:
    key: str
    checksum: str | None
    width: int | None
    height: int | None
    file_size: int | None

    @property
    def long_edge(self) -> int | None:
        if self.width is None or self.height is None:
            return None
        return max(self.width, self.height)


def _derivatives(entry: dict[str, Any]) -> list[Derivative]:
    found: list[Derivative] = []
    for key, value in (_obj(entry.get("derivatives")) or {}).items():
        fields = _obj(value)
        if not isinstance(key, str) or fields is None:
            continue
        checksum = fields.get("checksum")
        found.append(
            Derivative(
                key=key,
                checksum=checksum if isinstance(checksum, str) and checksum else None,
                width=_int(fields.get("width")),
                height=_int(fields.get("height")),
                file_size=_int(fields.get("fileSize")),
            )
        )
    return found


def choose(derivatives: list[Derivative]) -> Derivative | None:
    """Smallest numeric-key derivative whose long edge is >= 1920, else the largest."""

    usable = [
        d
        for d in derivatives
        if d.key.isascii() and d.key.isdigit() and d.checksum and d.long_edge is not None
    ]
    if not usable:
        return None
    big_enough = [d for d in usable if (d.long_edge or 0) >= DISPLAY_LONG_EDGE]
    if big_enough:
        return min(big_enough, key=lambda d: d.long_edge or 0)
    return max(usable, key=lambda d: d.long_edge or 0)


@dataclass
class Target:
    """The one photo used for the asset URL and download steps. Never printed."""

    guid: str
    derivative: Derivative


class Summary:
    """Counts from one listing. Holds guids only as a set for comparison, never printed."""

    def __init__(self, body: dict[str, Any]) -> None:
        ctag = body.get("streamCtag")
        self.ctag: str | None = ctag if isinstance(ctag, str) else None
        self.guids: set[str] = set()
        self.photos = 0
        self.videos = 0
        self.live_like = 0
        self.unusable = 0
        self.other_types: set[str] = set()
        self.keys: Counter[str] = Counter()
        self.long_edges: dict[str, list[int]] = {}
        self.file_sizes: dict[str, list[int]] = {}
        self.chosen: Counter[str] = Counter()
        self.created_present = 0
        self.created_parsed = 0
        self.batch_present = 0
        self.batch_parsed = 0
        self.both_dates = 0
        self.created_first = 0
        self.target: Target | None = None
        entries = body.get("photos")
        for item in entries if isinstance(entries, list) else []:
            entry = _obj(item)
            if entry is not None:
                self._add(entry)

    def _add(self, entry: dict[str, Any]) -> None:
        guid = entry.get("photoGuid")
        if isinstance(guid, str) and guid:
            self.guids.add(guid)
        media_type = entry.get("mediaAssetType")
        if media_type == VIDEO_TYPE:
            self.videos += 1
            return
        if isinstance(media_type, str) and media_type:
            self.other_types.add(media_type)
        self.photos += 1
        derivatives = _derivatives(entry)
        if any(VIDEO_STYLE_KEY.fullmatch(d.key) for d in derivatives):
            self.live_like += 1
        for derivative in derivatives:
            label = _label(derivative.key)
            self.keys[label] += 1
            if derivative.long_edge is not None:
                self.long_edges.setdefault(label, []).append(derivative.long_edge)
            if derivative.file_size is not None:
                self.file_sizes.setdefault(label, []).append(derivative.file_size)
        picked = choose(derivatives)
        if picked is None:
            self.unusable += 1
        else:
            self.chosen[_label(picked.key)] += 1
            if self.target is None and isinstance(guid, str) and guid:
                self.target = Target(guid, picked)
        self._add_dates(entry)

    def _add_dates(self, entry: dict[str, Any]) -> None:
        created = _date(entry.get("dateCreated"))
        batch = _date(entry.get("batchDateCreated"))
        if "dateCreated" in entry:
            self.created_present += 1
            self.created_parsed += created is not None
        if "batchDateCreated" in entry:
            self.batch_present += 1
            self.batch_parsed += batch is not None
        if created is not None and batch is not None:
            self.both_dates += 1
            self.created_first += created <= batch


def _range(values: list[int] | None) -> str:
    return f"min {min(values)} max {max(values)}" if values else "min n/a max n/a"


def print_summary(summary: Summary) -> None:
    live = str(summary.live_like) if summary.live_like else "not detectable"
    print(f"photos: {summary.photos}   videos: {summary.videos}   live-photo-like: {live}")
    print(f"entries with no usable derivative: {summary.unusable}")
    keys = sorted(summary.keys, key=lambda k: (not k.isdigit(), int(k) if k.isdigit() else 0, k))
    print(f"derivative keys: {', '.join(keys) if keys else 'none'}")
    for key in keys:
        print(
            f"  {key}: count {summary.keys[key]},"
            f" long edge {_range(summary.long_edges.get(key))},"
            f" fileSize {_range(summary.file_sizes.get(key))}"
        )
    chosen = ", ".join(f"{key} x{summary.chosen[key]}" for key in keys if summary.chosen[key])
    print(f"chosen derivative (1920 rule): {chosen or 'none'}")
    print(f"unknown mediaAssetType values: {len(summary.other_types)}")
    created = summary.created_present > 0 and summary.created_parsed == summary.created_present
    batch = summary.batch_present > 0 and summary.batch_parsed == summary.batch_present
    print(f"dates: dateCreated parses: {yes(created)}   batchDateCreated parses: {yes(batch)}")
    print(
        "dates: dateCreated <= batchDateCreated for"
        f" {summary.created_first} of {summary.both_dates}"
    )


class Check:
    """Runs the steps and keeps the counters. Holds the token; prints none of it."""

    def __init__(
        self,
        token: str,
        api: Transport,
        download: Transport,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._token = token
        self._api = api
        self._download = download
        self._clock = clock
        self._started = clock()
        self._host = computed_host(token)
        self.requests = 0
        self.rate_headers = False

    def _send(self, transport: Transport, request: HttpRequest) -> tuple[HttpResponse, int]:
        self.requests += 1
        started = self._clock()
        response = transport(request)
        if any(RATE_HEADER.search(name) for name in response.headers):
            self.rate_headers = True
        return response, round((self._clock() - started) * 1000)

    def _post(self, call: str, body: dict[str, Any], token: str) -> tuple[HttpResponse, int]:
        request = HttpRequest(
            method="POST",
            url=f"https://{self._host}/{token}/sharedstreams/{call}",
            headers=REQUEST_HEADERS,
            body=json.dumps(body).encode(),
            timeout=LISTING_TIMEOUT_SECONDS,
        )
        return self._send(self._api, request)

    def _webstream(self, ctag: str | None) -> tuple[HttpResponse, int]:
        return self._post("webstream", {"streamCtag": ctag}, self._token)

    def _moved_host(self, response: HttpResponse) -> str | None:
        host = (_json(response.body) or {}).get(MOVED_HOST_FIELD)
        if not isinstance(host, str):
            return None
        host = host.strip().lower()
        return host if PARTITION_HOST.fullmatch(host) else None

    def first_listing(self) -> Summary | None:
        """Listing 1, following one 330. Prints the partition, answer and listing lines."""

        response, elapsed = self._webstream(None)
        moved = response.status == MOVED_STATUS
        matches = "n/a"
        failure: CheckError | None = None
        if moved:
            host = self._moved_host(response)
            matches = yes(host is not None)
            if host is None:
                failure = RedirectHostRefusedError(MOVED_STATUS)
            else:
                self._host = host
                response, elapsed = self._webstream(None)
                if response.status == MOVED_STATUS:
                    failure = SecondRedirectError(MOVED_STATUS)
        body = _json(response.body) if response.status == 200 else None
        answered = body is not None and isinstance(body.get("photos"), list)
        print(f"partition: computed host answered directly: {yes(not moved and answered)}")
        print(f"partition: 330 redirect seen: {yes(moved)}")
        print(f"partition: redirect host matches the sharedstreams pattern: {matches}")
        print(f"album answered: {yes(answered)}")
        print(
            f"listing 1: status {response.status}, bytes {len(response.body)}, elapsed_ms {elapsed}"
        )
        if failure is not None:
            raise failure
        if body is None or not answered:
            return None
        summary = Summary(body)
        print_summary(summary)
        return summary

    def repeat_listings(self, first: Summary) -> None:
        response, _ = self._webstream(None)
        body = _json(response.body) if response.status == 200 else None
        second = Summary(body) if body is not None else None
        same = second is not None and second.guids == first.guids
        changed = second is not None and second.ctag != first.ctag
        print(f"listing 2 (streamCtag null): photoGuid set identical to listing 1: {yes(same)}")
        print(f"streamCtag changed between listings: {yes(changed)}")
        ctag = second.ctag if second is not None and second.ctag else first.ctag
        if ctag is None:
            print("listing 3 (returned streamCtag): skipped, no streamCtag returned")
            return
        response, _ = self._webstream(ctag)
        body = _json(response.body) if response.status == 200 else None
        entries = body.get("photos") if body is not None else None
        count = len(entries) if isinstance(entries, list) else 0
        print(
            f"listing 3 (returned streamCtag): status {response.status}, photos {count},"
            f" bytes {len(response.body)}"
        )

    def fetch_one(self, target: Target) -> None:
        response, _ = self._post("webasseturls", {"photoGuids": [target.guid]}, self._token)
        body = _json(response.body) if response.status == 200 else None
        items = _obj(body.get("items")) if body is not None else None
        checksum = target.derivative.checksum or ""
        item = _obj(items.get(checksum)) if items is not None else None
        print(
            f"webasseturls (1 guid): status {response.status},"
            f" items {len(items) if items is not None else 0},"
            f" chosen checksum present: {yes(item is not None)}"
        )
        if item is None:
            return
        location = item.get("url_location")
        path = item.get("url_path")
        if not isinstance(location, str) or not isinstance(path, str):
            raise AssetUrlMissingError(response.status)
        url = f"https://{location}{path}"
        if not host_allowed(url, (DOWNLOAD_HOST_SUFFIX,)):
            raise DownloadHostRefusedError(response.status)
        expiry = _date(item.get("url_expiry"))
        download, _ = self._send(
            self._download,
            HttpRequest(
                method="GET",
                url=url,
                headers={"user-agent": "frameflow"},
                max_bytes=DOWNLOAD_MAX_BYTES,
            ),
        )
        del url
        self._print_download(download, target.derivative)
        if expiry is None:
            print("url_expiry: not parsed")
        else:
            minutes = round((expiry - datetime.now(UTC)).total_seconds() / 60)
            print(f"url_expiry: {minutes} minutes from now")

    def _print_download(self, response: HttpResponse, listed: Derivative) -> None:
        data = response.body
        is_jpeg = data.startswith(b"\xff\xd8\xff")
        ok = response.status == 200 and bool(data)
        print(
            f"download: ok {yes(ok)}, status {response.status}, bytes {len(data)},"
            f" is JPEG: {yes(is_jpeg)}"
        )
        size: tuple[int, int] | None = None
        orientation: object = None
        if ok:
            try:
                with Image.open(BytesIO(data)) as image:
                    size = image.size
                    orientation = image.getexif().get(EXIF_ORIENTATION)
            except (OSError, ValueError, SyntaxError):
                size = None
        has_tag = orientation is not None
        upright = yes(orientation == 1) if has_tag else "n/a"
        print(f"download: EXIF orientation tag present: {yes(has_tag)}, value 1: {upright}")
        same = size is not None and size == (listed.width, listed.height)
        print(f"download: decoded size equals listed derivative size: {yes(same)}")

    def probe(self) -> None:
        """One listing request for a random token, on the host the album last used."""

        response, _ = self._post("webstream", {"streamCtag": None}, unknown_token(self._token))
        print(
            f"[{PROBE_FLAG}] unknown token: status {response.status},"
            f" JSON body: {yes(_json(response.body) is not None)},"
            f" 330: {yes(response.status == MOVED_STATUS)}"
        )

    def print_totals(self) -> None:
        print(f"rate headers seen (Retry-After or similar): {yes(self.rate_headers)}")
        elapsed = round((self._clock() - self._started) * 1000)
        print(f"requests made: {self.requests}   total elapsed_ms: {elapsed}")


def _report(error: Exception) -> None:
    """Print an error's class and HTTP status. Never its text: that could hold a value."""

    status = error.status if isinstance(error, CheckError) else 0
    print(f"error: {type(error).__name__} status={status}")


def run(token: str, probe: bool, api: Transport, download: Transport) -> int:
    check = Check(token, api, download)
    code = 0
    try:
        summary = check.first_listing()
        if summary is not None:
            check.repeat_listings(summary)
            if summary.target is not None:
                check.fetch_one(summary.target)
            else:
                print("webasseturls (1 guid): skipped, no photo with a usable derivative")
        else:
            code = 1
    except (CheckError, TransportError) as error:
        _report(error)
        code = 1
    check.print_totals()
    if probe:
        try:
            check.probe()
        except TransportError as error:
            _report(error)
            code = 1
    return code


def read_link() -> str:
    raw = getpass.getpass("Album link: ") if sys.stdin.isatty() else sys.stdin.readline()
    return raw.strip()


def main() -> int:
    arguments = sys.argv[1:]
    if arguments not in ([], [PROBE_FLAG]):
        print(
            f"usage: sharedstreams_manual_check.py [{PROBE_FLAG}]"
            " (the link is read at a hidden prompt, never from an argument)",
            file=sys.stderr,
        )
        return 2
    token = parse_link(read_link())
    print(f"link accepted by the token rule: {yes(token is not None)}")
    if token is None:
        return 2
    try:
        return run(
            token,
            bool(arguments),
            UrllibTransport(),
            UrllibTransport((DOWNLOAD_HOST_SUFFIX,)),
        )
    except Exception as error:
        # Last resort: no traceback and no message, so nothing from a response can leak.
        _report(error)
        return 1


if __name__ == "__main__":
    sys.exit(main())
