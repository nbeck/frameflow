"""SharedStreamsProvider listing and fetch (issue #157, SSb).

All data is synthetic; no network is used.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from urllib.parse import urlsplit

import pytest

from conftest import FakeTransport, ck_image, ck_jpeg, ss_fixture, ss_response
from frameflow.providers import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceProvider,
    ReferenceProviderError,
    ReferenceState,
    RenditionGone,
    SharedStreamsProvider,
    Throttled,
    sharedstreams,
)
from frameflow.providers.cloudkit import (
    DOWNLOAD_MAX_BYTES,
    REQUEST_TIMEOUT_SECONDS,
    HttpResponse,
    TransportError,
    UrllibTransport,
)
from frameflow.providers.sharedstreams import LISTING_TIMEOUT_SECONDS, computed_partition_host

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("sharedstreams_no_network")]

# The real token shape: 63 letters and digits, an underscore, then 14 more.
LONG = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
LONG_HOST = "p28-sharedstreams.icloud.com"  # "0S" in base62
SHORT_A = "A5SYNTHTOKEN0001"
SHORT_B = "B0zSYNTHTOKEN001"
MOVED_HOST = "p42-sharedstreams.icloud.com"
CDN_HOST = "synthetic.icloud-content.com"
GUID = "SYNTH-GUID-0001"
SUM = "synth-sum-aaaa"
CTAG = "SYNTH-CTAG-0001"
WEBSTREAM = "/sharedstreams/webstream"
ASSET_URLS = "/sharedstreams/webasseturls"
IMAGE = "/IMG_0001.JPG"
# The album name, people's names and captions in the fixtures: never read.
NAMES = ("SYNTHALBUMNAME", "SYNTHFIRST", "SYNTHLAST", "SYNTHCAPTION")
# Nothing a message or log line may hold: tokens, hosts, URLs, ids, checksums, names.
MARKERS = (
    "SYNTHETICTOKEN",
    "SYNTHTOKEN",
    "icloud.com",
    "icloud-content",
    "SIGNEDURLSYNTH",
    "https://",
    "SYNTH-GUID",
    "synth-sum",
    *NAMES,
)
CONFIRMED = ReferenceState(partition_host=LONG_HOST)
STORED = ReferenceState(partition_host=LONG_HOST, sync_token=CTAG)


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(transport: FakeTransport, token: str = LONG, **kwargs: Any) -> SharedStreamsProvider:
    return SharedStreamsProvider("lib-synth", token, transport=transport, clock=Clock(), **kwargs)


def raw(status: int, body: bytes = b"", headers: Mapping[str, str] | None = None) -> HttpResponse:
    return HttpResponse(status=status, headers=dict(headers or {}), body=body)


def add_stream(transport: FakeTransport, response: HttpResponse | BaseException | str) -> None:
    answer = ss_response(response) if isinstance(response, str) else response
    transport.add("POST", WEBSTREAM, answer)


def add_urls(
    transport: FakeTransport, response: HttpResponse | BaseException | None = None
) -> None:
    transport.add("POST", ASSET_URLS, response or ss_response("asset_urls"))


def add_image(
    transport: FakeTransport, response: HttpResponse | BaseException | None = None
) -> None:
    transport.add("GET", IMAGE, response or ck_image())


def hosts(transport: FakeTransport) -> list[str | None]:
    return [urlsplit(request.url).hostname for request in transport.requests]


def by_id(listing: ReferenceListing) -> dict[str, Any]:
    return {asset.provider_asset_id: asset for asset in listing.assets}


def derivative(
    width: object, height: object, checksum: object = "synth-sum-zzzz"
) -> dict[str, Any]:
    return {"checksum": checksum, "fileSize": "1000", "width": width, "height": height}


def album(*entries: object) -> HttpResponse:
    return ss_response({"streamCtag": "SYNTH-CTAG-0005", "photos": list(entries)})


def entry(derivatives: object, **fields: object) -> dict[str, Any]:
    return {"photoGuid": GUID, "derivatives": derivatives, **fields}


def assert_clean(text: str) -> None:
    for marker in MARKERS:
        assert marker not in text


# --- token and partition host ------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "host"),
    [
        (SHORT_A, "p05-sharedstreams.icloud.com"),  # A: one digit, zero padded
        (SHORT_B, "p61-sharedstreams.icloud.com"),  # B: two digits
        (LONG, LONG_HOST),  # the underscore is part of the token
        ("A0SYNTHTOKEN0001", "p00-sharedstreams.icloud.com"),
        ("AzSYNTHTOKEN0001", "p61-sharedstreams.icloud.com"),
        ("B10SYNTHTOKEN001", "p62-sharedstreams.icloud.com"),
        ("BzzSYNTHTOKEN001", "p3843-sharedstreams.icloud.com"),
        ("a0ZSYNTHTOKEN001", "p35-sharedstreams.icloud.com"),  # not "A": two digits
        ("A5SYNTH_TOKEN001", "p05-sharedstreams.icloud.com"),
    ],
)
def test_partition_host_is_computed_from_the_token(
    fake_transport: FakeTransport, token: str, host: str
) -> None:
    add_stream(fake_transport, "listing_empty")

    listing = make(fake_transport, token).list_changes(ReferenceState())

    assert computed_partition_host(token) == host
    assert hosts(fake_transport) == [host]
    assert fake_transport.paths() == [f"/{token}{WEBSTREAM}"]
    assert listing.state.partition_host == host


@pytest.mark.parametrize(
    "token",
    [
        "",
        "A5SYNTH",  # too short
        "A" + "5" * 128,  # too long
        "05SYNTHTOKEN0001",  # must start with a letter
        "A_SYNTHTOKEN0001",  # underscore where the partition digit goes
        "B0_SYNTHTOKEN001",
        "B_0SYNTHTOKEN001",
        LONG + ";SYNTHSUFFIX",
        "A5SYNTH/TOKEN001",
        "A5SYNTH TOKEN001",
    ],
)
def test_a_token_outside_the_rule_is_refused_with_fixed_text(token: str) -> None:
    with pytest.raises(ValueError, match="not a legacy shared album token") as caught:
        SharedStreamsProvider("lib-synth", token)

    assert "SYNTH" not in str(caught.value)
    assert computed_partition_host(token) is None


def test_a_stored_host_wins_over_the_computed_one(fake_transport: FakeTransport) -> None:
    stored = "p07-sharedstreams.icloud.com"
    add_stream(fake_transport, "listing_empty")
    add_stream(fake_transport, "listing_empty")
    add_stream(fake_transport, "listing_empty")

    make(fake_transport).list_changes(ReferenceState(partition_host=stored))
    make(fake_transport, partition_host="P07-SharedStreams.iCloud.com").list_changes(
        ReferenceState()
    )
    make(fake_transport, partition_host="evil.example").list_changes(
        ReferenceState(partition_host="p07-sharedstreams.icloud.com.evil.example")
    )

    assert hosts(fake_transport) == [stored, stored, LONG_HOST]


def test_repr_and_default_transports_hold_no_token() -> None:
    provider = SharedStreamsProvider("lib-synth", f"  {LONG}  ")
    typed: ReferenceProvider = provider

    assert repr(provider) == "SharedStreamsProvider(library_id='lib-synth')"
    assert typed.provider == "ss"
    assert isinstance(provider._transport, UrllibTransport)
    assert isinstance(provider._download_transport, UrllibTransport)
    assert provider._download_transport is not provider._transport


# --- partition move (330) ----------------------------------------------------------------


def test_a_partition_move_is_followed_once_and_returned_in_state(
    fake_transport: FakeTransport,
) -> None:
    add_stream(fake_transport, ss_response("moved", status=330))
    add_stream(fake_transport, "listing_full")

    listing = make(fake_transport).list_changes(ReferenceState())

    assert hosts(fake_transport) == [LONG_HOST, MOVED_HOST]
    assert fake_transport.bodies() == [{"streamCtag": None}] * 2
    assert listing.state == ReferenceState(partition_host=MOVED_HOST, sync_token=CTAG)
    assert listing.complete is True


def test_an_upper_case_moved_host_is_normalised(fake_transport: FakeTransport) -> None:
    moved = {"X-Apple-MMe-Host": "P42-SharedStreams.iCloud.COM"}
    add_stream(fake_transport, ss_response(moved, status=330))
    add_stream(fake_transport, "listing_empty")

    listing = make(fake_transport).list_changes(ReferenceState())

    assert hosts(fake_transport) == [LONG_HOST, MOVED_HOST]
    assert listing.state.partition_host == MOVED_HOST


def test_a_second_partition_move_is_refused(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, ss_response("moved", status=330))
    add_stream(fake_transport, ss_response({"X-Apple-MMe-Host": LONG_HOST}, status=330))

    with pytest.raises(ProviderUnavailable, match="moved more than once") as caught:
        make(fake_transport).list_changes(ReferenceState())

    assert caught.value.status == 330
    assert_clean(str(caught.value))


def test_one_move_per_call_covers_the_shortcut_and_the_full_listing(
    fake_transport: FakeTransport,
) -> None:
    add_stream(fake_transport, ss_response("moved", status=330))
    add_stream(fake_transport, ss_response({"streamCtag": "SYNTH-CTAG-0009", "photos": []}))
    add_stream(fake_transport, ss_response({"X-Apple-MMe-Host": LONG_HOST}, status=330))

    with pytest.raises(ProviderUnavailable, match="moved more than once"):
        make(fake_transport).list_changes(STORED)

    assert hosts(fake_transport) == [LONG_HOST, MOVED_HOST, MOVED_HOST]


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b'{"X-Apple-MMe-Host": "evil.example"}',
        b'{"X-Apple-MMe-Host": "p1-sharedstreams.icloud.com.evil.example"}',
        b'{"X-Apple-MMe-Host": "p1234-sharedstreams.icloud.com"}',
        b'{"X-Apple-MMe-Host": "p42-sharedstreams.icloud.com/SYNTHPATH"}',
        b'{"X-Apple-MMe-Host": 42}',
        b"<html>moved</html>",
        b"[]",
    ],
)
def test_a_move_without_a_valid_host_is_refused(fake_transport: FakeTransport, body: bytes) -> None:
    add_stream(fake_transport, raw(330, body))

    with pytest.raises(ProviderUnavailable, match="without a valid host") as caught:
        make(fake_transport).list_changes(ReferenceState())

    assert caught.value.status == 330
    assert hosts(fake_transport) == [LONG_HOST]
    assert_clean(str(caught.value))


def test_a_move_on_webasseturls_is_followed_once_and_kept_in_memory(
    fake_transport: FakeTransport,
) -> None:
    add_urls(fake_transport, ss_response("moved", status=330))
    add_urls(fake_transport)
    add_image(fake_transport)
    add_urls(fake_transport)
    add_image(fake_transport)
    provider = make(fake_transport)

    provider.fetch_rendition(GUID, rendition_checksum=SUM)
    provider.fetch_rendition(GUID, rendition_checksum=SUM)

    assert hosts(fake_transport) == [LONG_HOST, MOVED_HOST, CDN_HOST, MOVED_HOST, CDN_HOST]


# --- listing -----------------------------------------------------------------------------


def test_an_empty_album_is_a_complete_empty_listing(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, "listing_empty")

    listing = make(fake_transport).list_changes(ReferenceState())

    assert listing == ReferenceListing(
        assets=(),
        removed=frozenset(),
        complete=True,
        state=ReferenceState(
            partition_host=LONG_HOST,
            sync_token="SYNTH-CTAG-0000",  # noqa: S106 - synthetic
        ),
        skipped_videos=0,
        skipped_live_video_parts=0,
        fingerprint_mismatches=0,
    )
    assert fake_transport.bodies() == [{"streamCtag": None}]


def test_a_full_listing_is_complete_and_maps_the_named_fields(
    fake_transport: FakeTransport,
) -> None:
    add_stream(fake_transport, "listing_full")

    listing = make(fake_transport).list_changes(ReferenceState())

    assert listing.complete is True
    assert listing.removed == frozenset()
    assert listing.state == ReferenceState(partition_host=LONG_HOST, sync_token=CTAG)
    assert sorted(by_id(listing)) == [f"SYNTH-GUID-000{n}" for n in (1, 2, 3)]
    asset = by_id(listing)[GUID]
    assert asset.original_type == "public.jpeg"
    assert (asset.width, asset.height) == (2048, 1536)  # the derivative's, not the original's
    assert asset.change_tag == asset.rendition.checksum == SUM
    assert asset.rendition.name == "2048"
    assert (asset.rendition.size, asset.rendition.width, asset.rendition.height) == (
        900001,
        2048,
        1536,
    )
    assert asset.taken_at == datetime(2020, 1, 1, 10, 0, tzinfo=UTC)
    assert asset.added_at == datetime(2020, 2, 1, 12, 30, tzinfo=UTC)
    assert asset.orientation is None
    portrait = by_id(listing)["SYNTH-GUID-0002"]
    assert (portrait.width, portrait.height, portrait.rendition.name) == (1536, 2048, "2048")
    for name in NAMES:
        assert name not in repr(listing)
    for request in fake_transport.requests:
        assert request.headers == {"content-type": "text/plain", "user-agent": "frameflow"}


def test_an_unchanged_ctag_gives_an_empty_incomplete_listing(
    fake_transport: FakeTransport,
) -> None:
    add_stream(fake_transport, "listing_unchanged")

    listing = make(fake_transport).list_changes(STORED)

    assert fake_transport.bodies() == [{"streamCtag": CTAG}]
    assert listing == ReferenceListing(
        assets=(),
        removed=frozenset(),
        complete=False,
        state=STORED,
        skipped_videos=0,
        skipped_live_video_parts=0,
        fingerprint_mismatches=0,
    )


@pytest.mark.parametrize(
    "answer",
    [
        ss_response({"streamCtag": "SYNTH-CTAG-0009", "photos": []}),  # a new ctag
        ss_response("listing_full"),  # photos came back
        ss_response({"photos": []}),  # no ctag in the answer
        ss_response({"streamCtag": CTAG}),  # no photos list
        ss_response({"error": 1}),
        raw(200, b"<html>"),
        raw(400),
        raw(404),
    ],
)
def test_any_other_ctag_answer_falls_back_to_a_full_listing(
    fake_transport: FakeTransport, answer: HttpResponse
) -> None:
    add_stream(fake_transport, answer)
    add_stream(fake_transport, "listing_full")

    listing = make(fake_transport).list_changes(STORED)

    assert fake_transport.bodies() == [{"streamCtag": CTAG}, {"streamCtag": None}]
    assert listing.complete is True
    assert len(listing.assets) == 3
    assert listing.state == STORED


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (raw(429), Throttled),
        (raw(503, headers={"retry-after": "30"}), Throttled),
        (raw(500), ProviderUnavailable),
        (TransportError("timeout"), ProviderUnavailable),
    ],
)
def test_a_failed_ctag_request_is_not_followed_by_a_full_listing(
    fake_transport: FakeTransport,
    answer: HttpResponse | BaseException,
    error: type[ReferenceProviderError],
) -> None:
    add_stream(fake_transport, answer)

    with pytest.raises(error):
        make(fake_transport).list_changes(STORED)

    assert len(fake_transport.requests) == 1


def test_no_stored_ctag_and_the_daily_full_relist_ask_for_a_full_listing(
    fake_transport: FakeTransport,
) -> None:
    add_stream(fake_transport, "listing_full")
    add_stream(fake_transport, "listing_full")
    provider = make(fake_transport)

    first = provider.list_changes(CONFIRMED)
    relist = provider.list_changes(replace(STORED, sync_token=None))  # what full_relist sends

    assert fake_transport.bodies() == [{"streamCtag": None}] * 2
    assert first.complete is True
    assert relist.complete is True


def test_the_listing_timeout_is_used_only_for_webstream(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, ss_response({"streamCtag": "SYNTH-CTAG-0009", "photos": []}))
    add_stream(fake_transport, "listing_full")
    add_urls(fake_transport)
    add_image(fake_transport)
    provider = make(fake_transport)

    provider.list_changes(STORED)
    provider.fetch_rendition(GUID, rendition_checksum=SUM)

    assert LISTING_TIMEOUT_SECONDS == 60.0
    assert [request.timeout for request in fake_transport.requests] == [
        LISTING_TIMEOUT_SECONDS,
        LISTING_TIMEOUT_SECONDS,
        REQUEST_TIMEOUT_SECONDS,
        REQUEST_TIMEOUT_SECONDS,
    ]


@pytest.mark.parametrize(
    ("derivatives", "chosen"),
    [
        # the smallest one whose long edge is at least 1920
        ({"342": (342, 256), "1920": (1920, 1280), "2048": (2048, 1365)}, "1920"),
        ({"342": (256, 342), "2049": (1537, 2049), "3024": (2268, 3024)}, "2049"),
        # none reaches 1920: the largest
        ({"342": (342, 256), "1024": (1024, 768)}, "1024"),
        # keys that are not all digits are ignored
        ({"342": (342, 256), "2048p": (2048, 1152), "PosterFrame": (1920, 1080)}, "342"),
    ],
)
def test_the_display_derivative_is_chosen_by_long_edge(
    fake_transport: FakeTransport, derivatives: dict[str, tuple[int, int]], chosen: str
) -> None:
    listed = {
        key: derivative(str(width), str(height), f"synth-sum-{key}")
        for key, (width, height) in derivatives.items()
    }
    add_stream(fake_transport, album(entry(listed)))

    (asset,) = make(fake_transport).list_changes(ReferenceState()).assets

    assert asset.rendition.name == chosen
    assert asset.rendition.checksum == f"synth-sum-{chosen}"
    assert (asset.width, asset.height) == derivatives[chosen]


def test_entries_without_a_usable_derivative_are_skipped_and_counted(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=sharedstreams.LOGGER_NAME)
    add_stream(
        fake_transport,
        album(
            entry({"2048": derivative(2048, 1536)}),  # ints are accepted; kept
            entry({"2048": derivative("2048", "1536", checksum=None)}),
            entry({"2048": derivative("0", "1536")}),
            entry({"2048": derivative("wide", "1536")}),
            entry({"2048": derivative(True, "1536")}),
            entry({"2048": "synthetic"}),
            entry({"2048p": derivative("2048", "1152")}),
            entry({}),
            entry(None),
            {"derivatives": {"2048": derivative("2048", "1536")}},  # no photoGuid
            "synthetic",
        ),
    )

    listing = make(fake_transport).list_changes(ReferenceState())

    assert len(listing.assets) == 1
    assert listing.assets[0].rendition.size == 1000
    assert "assets=1 skipped_videos=0 unusable=10" in caplog.text


def test_a_derivative_without_a_file_size_lists_size_zero(fake_transport: FakeTransport) -> None:
    add_stream(
        fake_transport, album(entry({"2048": {"checksum": SUM, "width": "2048", "height": "1"}}))
    )

    (asset,) = make(fake_transport).list_changes(ReferenceState()).assets

    assert asset.rendition.size == 0


def test_videos_are_skipped_and_counted(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, "listing_with_video")

    listing = make(fake_transport).list_changes(ReferenceState())

    assert list(by_id(listing)) == [GUID]
    assert listing.skipped_videos == 1
    assert listing.skipped_live_video_parts == 0
    assert listing.fingerprint_mismatches == 0


def test_an_unknown_media_type_is_treated_as_a_photo(fake_transport: FakeTransport) -> None:
    add_stream(
        fake_transport, album(entry({"2048": derivative("2048", "1536")}, mediaAssetType="synth"))
    )

    listing = make(fake_transport).list_changes(ReferenceState())

    assert list(by_id(listing)) == [GUID]
    assert listing.skipped_videos == 0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2021-06-05T04:03:02Z", datetime(2021, 6, 5, 4, 3, 2, tzinfo=UTC)),
        ("2021-06-05T04:03:02", datetime(2021, 6, 5, 4, 3, 2, tzinfo=UTC)),
        ("2021-06-05T04:03:02+02:00", datetime(2021, 6, 5, 2, 3, 2, tzinfo=UTC)),
        ("yesterday", None),
        ("", None),
        (1622865782, None),
        (None, None),
    ],
)
def test_dates_parse_and_a_bad_date_is_none(
    fake_transport: FakeTransport, value: object, expected: datetime | None
) -> None:
    listed = entry({"2048": derivative("2048", "1536")}, dateCreated=value, batchDateCreated=value)
    add_stream(fake_transport, album(listed))

    (asset,) = make(fake_transport).list_changes(ReferenceState()).assets

    assert asset.taken_at == expected
    assert asset.added_at == expected


# --- fetch -------------------------------------------------------------------------------


def test_fetch_is_one_url_lookup_and_one_download_with_no_listing(
    fake_transport: FakeTransport,
) -> None:
    jpeg = ck_jpeg()
    add_urls(fake_transport)
    add_image(fake_transport, ck_image(jpeg))

    data = make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)

    assert data == jpeg
    lookup, download = fake_transport.requests
    assert fake_transport.paths() == [
        f"/{LONG}{ASSET_URLS}",
        "/S/SIGNEDURLSYNTH-large/IMG_0001.JPG",
    ]
    assert fake_transport.bodies()[0] == {"photoGuids": [GUID]}
    assert lookup.timeout == download.timeout == REQUEST_TIMEOUT_SECONDS
    # https, although the fixture's location entry says http; no credentials on the download.
    assert download.url.startswith(f"https://{CDN_HOST}/S/SIGNEDURLSYNTH-large/")
    assert download.headers == {"user-agent": "frameflow"}
    assert download.body is None
    assert download.max_bytes == DOWNLOAD_MAX_BYTES == 64 * 1024 * 1024


@pytest.mark.parametrize(("guid", "checksum"), [("", SUM), (GUID, None), (GUID, "")])
def test_fetch_without_an_id_or_a_checksum_makes_no_request(
    fake_transport: FakeTransport, guid: str, checksum: str | None
) -> None:
    with pytest.raises(ValueError, match="must not be empty") as caught:
        make(fake_transport).fetch_rendition(guid, rendition_checksum=checksum)

    assert fake_transport.requests == []
    assert_clean(str(caught.value))


def test_a_checksum_the_album_no_longer_lists_is_rendition_gone(
    fake_transport: FakeTransport,
) -> None:
    add_urls(fake_transport, ss_response("asset_urls_missing"))

    with pytest.raises(RenditionGone, match="rendition not listed") as caught:
        make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)

    assert len(fake_transport.requests) == 1
    assert_clean(str(caught.value))


@pytest.mark.parametrize("status", [403, 404, 410])
def test_an_expired_url_gets_one_fresh_lookup(fake_transport: FakeTransport, status: int) -> None:
    jpeg = ck_jpeg()
    add_urls(fake_transport)
    add_image(fake_transport, raw(status))
    add_urls(fake_transport)
    add_image(fake_transport, ck_image(jpeg))

    assert make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM) == jpeg
    assert len(fake_transport.requests) == 4


@pytest.mark.parametrize("status", [403, 404, 410])
def test_a_second_expired_url_is_rendition_gone(fake_transport: FakeTransport, status: int) -> None:
    for _ in range(2):
        add_urls(fake_transport)
        add_image(fake_transport, raw(status))

    with pytest.raises(RenditionGone, match="gone after a fresh lookup") as caught:
        make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)

    assert type(caught.value) is RenditionGone  # never LinkRevoked on the fetch path
    assert caught.value.status == status
    assert len(fake_transport.requests) == 4
    assert_clean(str(caught.value))


@pytest.mark.parametrize(
    "location",
    [
        "evil.example",
        "synthetic.icloud-content.com.evil.example",
        "synthetic.icloud-content.com@evil.example",
        "evil.example/synthetic.icloud-content.com",
        "synthetic.icloud-content.com:8443",
        "icloud-content.com",
    ],
)
def test_a_download_host_outside_the_cdn_is_refused(
    fake_transport: FakeTransport, location: str
) -> None:
    item = {"url_location": location, "url_path": "/S/SIGNEDURLSYNTH/IMG_0001.JPG"}
    add_urls(fake_transport, ss_response({"items": {SUM: item}}))

    with pytest.raises(ProviderUnavailable, match="download host not allowed") as caught:
        make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)

    assert len(fake_transport.requests) == 1  # the download is never sent
    assert_clean(str(caught.value))


@pytest.mark.parametrize(
    "body",
    [
        {"items": []},
        {"items": {SUM: "synthetic"}},
        {"items": {SUM: {"url_location": CDN_HOST}}},
        {"items": {SUM: {"url_location": 7, "url_path": "/S/IMG_0001.JPG"}}},
        {"items": {SUM: {"url_location": CDN_HOST, "url_path": "S/IMG_0001.JPG"}}},
        {},
    ],
)
def test_an_asset_url_answer_of_the_wrong_shape_is_unavailable(
    fake_transport: FakeTransport, body: dict[str, Any]
) -> None:
    add_urls(fake_transport, ss_response(body))

    with pytest.raises(ProviderUnavailable, match="unexpected response shape"):
        make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)

    assert len(fake_transport.requests) == 1


def test_an_empty_download_is_unavailable(fake_transport: FakeTransport) -> None:
    add_urls(fake_transport)
    add_image(fake_transport, ck_image(b""))

    with pytest.raises(ProviderUnavailable, match="empty response"):
        make(fake_transport).fetch_rendition(GUID, rendition_checksum=SUM)


def test_a_download_over_the_cap_is_unavailable(
    fake_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sharedstreams, "DOWNLOAD_MAX_BYTES", 100)
    add_urls(fake_transport)
    add_image(fake_transport, ck_image(b"\xff" * 101))
    add_urls(fake_transport)
    add_image(fake_transport, TransportError("response too large"))
    provider = make(fake_transport)

    for _ in range(2):
        with pytest.raises(ProviderUnavailable, match="over the size cap"):
            provider.fetch_rendition(GUID, rendition_checksum=SUM)

    assert fake_transport.requests[1].max_bytes == 100


def test_downloads_use_the_download_transport(fake_transport: FakeTransport) -> None:
    downloads = FakeTransport()
    add_urls(fake_transport)
    add_image(downloads)

    make(fake_transport, download_transport=downloads).fetch_rendition(GUID, rendition_checksum=SUM)

    assert len(fake_transport.requests) == len(downloads.requests) == 1


# --- error mapping -----------------------------------------------------------------------

FAILURES: list[
    tuple[HttpResponse | BaseException, type[ReferenceProviderError], int | None, str]
] = [
    (raw(429), Throttled, 429, "throttled, retry after 3600 s"),
    (raw(429, headers={"retry-after": "120"}), Throttled, 429, "retry after 120 s"),
    (raw(429, headers={"retry-after": "soon"}), Throttled, 429, "retry after 3600 s"),
    (raw(503, headers={"retry-after": "30"}), Throttled, 503, "retry after 30 s"),
    (raw(503), ProviderUnavailable, 503, "server error"),
    (raw(503, headers={"retry-after": "-5"}), ProviderUnavailable, 503, "server error"),
    (
        raw(500, b"SYNTHALBUMNAME https://p28-sharedstreams.icloud.com"),
        ProviderUnavailable,
        500,
        "server error",
    ),
    (raw(400), ProviderUnavailable, 400, "request refused"),
    (raw(401), ProviderUnavailable, 401, "request refused"),
    (raw(301, headers={"location": "https://evil.example"}), ProviderUnavailable, 301, "refused"),
    (TransportError("timeout"), ProviderUnavailable, None, "timeout"),
    (TimeoutError("SYNTHTOKEN"), ProviderUnavailable, None, "timeout"),
    (TransportError("network error"), ProviderUnavailable, None, "network error"),
    (TransportError(f"https://{LONG_HOST}/{LONG}"), ProviderUnavailable, None, "network error"),
    (OSError(f"https://{LONG_HOST}/{LONG}"), ProviderUnavailable, None, "network error"),
    (TransportError("response too large"), ProviderUnavailable, None, "over the size cap"),
    (TransportError("redirect refused"), ProviderUnavailable, None, "redirect refused"),
]
SHAPES = [raw(200, b"<html>SYNTHALBUMNAME</html>"), raw(200, b"[]"), ss_response({"photos": {}})]


@pytest.mark.parametrize("call", ["webstream", "webasseturls", "download"])
@pytest.mark.parametrize(("answer", "error", "status", "text"), FAILURES)
def test_failures_map_to_fixed_errors_on_every_call(
    fake_transport: FakeTransport,
    call: str,
    answer: HttpResponse | BaseException,
    error: type[ReferenceProviderError],
    status: int | None,
    text: str,
) -> None:
    seen: list[int] = []
    provider = make(fake_transport, on_request=lambda: seen.append(1))
    with pytest.raises(ReferenceProviderError) as caught:
        if call == "webstream":
            add_stream(fake_transport, answer)
            provider.list_changes(CONFIRMED)
        elif call == "webasseturls":
            add_urls(fake_transport, answer)
            provider.fetch_rendition(GUID, rendition_checksum=SUM)
        else:
            add_urls(fake_transport)
            add_image(fake_transport, answer)
            provider.fetch_rendition(GUID, rendition_checksum=SUM)

    assert type(caught.value) is error
    assert caught.value.status == status
    assert str(caught.value).startswith(f"sharedstreams {call}: ")
    assert text in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert_clean(str(caught.value))
    assert len(seen) == len(fake_transport.requests)


@pytest.mark.parametrize("answer", SHAPES)
def test_a_listing_of_the_wrong_shape_is_unavailable(
    fake_transport: FakeTransport, answer: HttpResponse
) -> None:
    add_stream(fake_transport, answer)

    with pytest.raises(ProviderUnavailable, match="unexpected response shape") as caught:
        make(fake_transport).list_changes(CONFIRMED)

    assert_clean(str(caught.value))


def test_retry_after_accepts_an_http_date(fake_transport: FakeTransport) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=300), usegmt=True)
    add_stream(fake_transport, raw(429, headers={"retry-after": when}))

    with pytest.raises(Throttled) as caught:
        make(fake_transport).list_changes(ReferenceState())

    assert 280 < caught.value.retry_after <= 300


def test_404_at_a_confirmed_host_is_link_revoked(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, raw(404))
    add_stream(fake_transport, raw(404))  # the ctag request: decided by the full listing
    add_stream(fake_transport, raw(404))
    provider = make(fake_transport)

    for state in (CONFIRMED, STORED):
        with pytest.raises(LinkRevoked, match="album not found") as caught:
            provider.list_changes(state)
        assert caught.value.status == 404
        assert_clean(str(caught.value))

    assert fake_transport.bodies() == [
        {"streamCtag": None},
        {"streamCtag": CTAG},
        {"streamCtag": None},
    ]


def test_404_at_an_unconfirmed_host_is_unavailable(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, raw(404))  # no stored host
    add_stream(fake_transport, raw(404))  # a host given to the constructor is not confirmed
    add_stream(fake_transport, ss_response("moved", status=330))
    add_stream(fake_transport, raw(404))  # the stored host moved: the new one is not confirmed
    states = (ReferenceState(), ReferenceState(), CONFIRMED)
    providers = (make(fake_transport), make(fake_transport, partition_host=LONG_HOST))

    for provider, state in zip((*providers, providers[0]), states, strict=True):
        with pytest.raises(ProviderUnavailable) as caught:
            provider.list_changes(state)
        assert type(caught.value) is ProviderUnavailable
        assert caught.value.status == 404


def test_404_on_the_fetch_path_is_never_link_revoked(fake_transport: FakeTransport) -> None:
    add_stream(fake_transport, "listing_full")
    add_urls(fake_transport, raw(404))
    provider = make(fake_transport)
    provider.list_changes(CONFIRMED)

    with pytest.raises(ProviderUnavailable) as caught:
        provider.fetch_rendition(GUID, rendition_checksum=SUM)

    assert type(caught.value) is ProviderUnavailable
    assert caught.value.status == 404


# --- request budget and logs -------------------------------------------------------------


def test_on_request_is_called_once_per_request(fake_transport: FakeTransport) -> None:
    seen: list[int] = []
    provider = make(fake_transport, on_request=lambda: seen.append(1))
    add_stream(fake_transport, "listing_unchanged")  # shortcut: 1
    add_stream(fake_transport, ss_response({"photos": []}))  # fallback: 2
    add_stream(fake_transport, "listing_full")
    add_stream(fake_transport, ss_response("moved", status=330))  # move: 2
    add_stream(fake_transport, "listing_full")
    add_urls(fake_transport)  # fetch with one expired URL: 4
    add_image(fake_transport, raw(410))
    add_urls(fake_transport)
    add_image(fake_transport)
    counts = []

    for call in (
        lambda: provider.list_changes(STORED),
        lambda: provider.list_changes(STORED),
        lambda: provider.list_changes(ReferenceState()),
        lambda: provider.fetch_rendition(GUID, rendition_checksum=SUM),
    ):
        call()
        counts.append(len(seen))

    assert counts == [1, 3, 5, 9]
    assert len(seen) == len(fake_transport.requests)


def test_logs_hold_counts_only(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    add_stream(fake_transport, ss_response("moved", status=330))
    add_stream(fake_transport, "listing_with_video")
    add_urls(fake_transport)
    add_image(fake_transport, raw(410))
    add_urls(fake_transport)
    add_image(fake_transport)
    add_stream(fake_transport, raw(429))
    add_stream(fake_transport, raw(404, ss_fixture("listing_full")["streamName"].encode()))
    provider = make(fake_transport)

    provider.list_changes(ReferenceState())
    provider.fetch_rendition(GUID, rendition_checksum=SUM)
    with pytest.raises(Throttled):
        provider.list_changes(ReferenceState())
    with pytest.raises(LinkRevoked):
        provider.list_changes(ReferenceState(partition_host=MOVED_HOST))

    logged = " ".join(record.getMessage() for record in caplog.records)
    assert "listing library=lib-synth complete=True assets=1 skipped_videos=1" in logged
    assert "fetch library=lib-synth bytes=" in logged
    assert "error=LinkRevoked status=404" in logged
    assert_clean(logged)
    for record in caplog.records:
        assert_clean(str(record.args))
