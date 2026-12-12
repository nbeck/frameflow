"""CloudKitProvider listing and fetch (RM3a/RM3b, issue #141).

All data is synthetic; no network is used.
"""

from __future__ import annotations

import copy
import io
import json
import logging
import traceback
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from PIL import Image

from conftest import FakeTransport, ck_fixture, ck_image, ck_jpeg, ck_response
from frameflow.providers import (
    CloudKitProvider,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceProviderError,
    ReferenceState,
    RenditionGone,
    Throttled,
    TokenExpired,
    cloudkit,
)
from frameflow.providers.cloudkit import (
    DOWNLOAD_MAX_BYTES,
    HttpRequest,
    HttpResponse,
    TransportError,
    UrllibTransport,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("cloudkit_no_network")]

LINK = "LINKTOKENSYNTH-0123456789abcdef"
ANON = "ANONTOKENSYNTH0001"
ZONE_NAME = "SharedCollection-00000000-0000-4000-8000-0000000000aa"
OWNER = "_synthetic_owner"
PARTITION = "p00-ckdatabasews.icloud.com"
D2020 = datetime(2020, 1, 1, tzinfo=UTC)
MARKERS = ("LINKTOKENSYNTH", "ANONTOKENSYNTH", "SIGNEDURLSYNTH")
CDN = "https://cvws.icloud-content.com"


def master(n: int) -> str:
    return f"SynthMaster{n:04d}+AAAAAAAA/AAA"


STORED = ReferenceState(
    zone_name=ZONE_NAME,
    zone_owner=OWNER,
    partition_host=PARTITION,
    sync_token="SYNCTOKENSYNTH-1",  # noqa: S106 - synthetic
)


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(transport: FakeTransport, clock: Clock | None = None) -> CloudKitProvider:
    return CloudKitProvider("lib-synth", LINK, transport=transport, clock=clock or Clock())


def add_resolve(transport: FakeTransport, response: HttpResponse | None = None) -> None:
    transport.add("POST", "/public/records/resolve", response or ck_response("resolve_ok"))


def add_changes(transport: FakeTransport, response: HttpResponse | BaseException) -> None:
    transport.add("POST", "/shared/changes/zone", response)


def add_full(transport: FakeTransport) -> None:
    add_changes(transport, ck_response("changes_full_page1"))
    add_changes(transport, ck_response("changes_full_page2"))


def by_id(listing: ReferenceListing) -> dict[str, Any]:
    return {asset.provider_asset_id: asset for asset in listing.assets}


# --- full listing ----------------------------------------------------------------------


def test_full_listing_merges_pages_and_counts_skips(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    listing = make(fake_transport).list_changes(ReferenceState())

    assert sorted(by_id(listing)) == sorted(master(n) for n in (1, 2, 3, 5, 6, 7))
    assert listing.complete is True
    assert listing.removed == frozenset()
    assert listing.skipped_videos == 1
    assert listing.skipped_live_video_parts == 1
    assert listing.fingerprint_mismatches == 1
    assert listing.state == ReferenceState(
        zone_name=ZONE_NAME,
        zone_owner=OWNER,
        partition_host=PARTITION,
        sync_token="SYNCTOKENSYNTH-1",  # noqa: S106 - synthetic
    )
    page1, page2 = fake_transport.bodies()[1:]
    assert "syncToken" not in page1["zones"][0]
    assert page2["zones"][0]["syncToken"] == "SYNCTOKENSYNTH-P1"


def test_full_listing_maps_master_and_entry_fields(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    asset = by_id(make(fake_transport).list_changes(ReferenceState()))[master(1)]

    assert asset.original_type == "public.heic"
    assert (asset.width, asset.height) == (4032, 3024)
    assert asset.change_tag == "synth-tag-1"
    assert asset.taken_at == D2020 + timedelta(days=1)
    assert asset.added_at == D2020 + timedelta(days=101)
    assert asset.orientation == 1
    assert asset.rendition.name == "resJPEGMed"
    assert asset.rendition.checksum == "SYNTHCHK-0001-JPEGMed"
    assert (asset.rendition.size, asset.rendition.width, asset.rendition.height) == (
        100001,
        1536,
        1152,
    )


def test_rendition_order_and_masters_without_rendition(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.providers.cloudkit")
    add_resolve(fake_transport)
    add_full(fake_transport)

    assets = by_id(make(fake_transport).list_changes(ReferenceState()))

    assert assets[master(1)].rendition.name == "resJPEGMed"
    assert assets[master(2)].rendition.name == "resJPEGLarge"
    assert assets[master(3)].rendition.name == "resOriginal"
    assert master(9) not in assets  # only a thumbnail
    assert "no_rendition=1" in caplog.text


def test_duplicate_entries_give_one_asset_from_earliest_entry(
    fake_transport: FakeTransport,
) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    asset = by_id(make(fake_transport).list_changes(ReferenceState()))[master(6)]

    assert asset.orientation == 6
    assert asset.added_at == D2020 + timedelta(days=120)


def test_pair_split_across_pages_still_pairs(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    asset = by_id(make(fake_transport).list_changes(ReferenceState()))[master(7)]

    assert asset.added_at == D2020 + timedelta(days=107)


def test_orphan_master_and_video_are_left_out(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    assets = by_id(make(fake_transport).list_changes(ReferenceState()))

    assert master(8) not in assets  # no entry: not in the album
    assert master(4) not in assets  # video
    assert assets[master(5)].original_type == "public.heic"  # Live Photo still kept (D7)


# --- request shapes (from the spike 2 client) ------------------------------------------


def test_request_shapes_follow_spike_client(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))

    make(fake_transport).list_changes(STORED)

    resolve, changes = fake_transport.requests
    resolve_url = urlsplit(resolve.url)
    assert resolve_url.netloc == "ckdatabasews.icloud.com"
    assert resolve_url.path == (
        "/database/1/com.apple.photos.cloud/production/public/records/resolve"
    )
    assert parse_qs(resolve_url.query)["sharing_url_key"] == [LINK]
    assert json.loads(resolve.body or b"") == {"shortGUIDs": [{"value": LINK}]}

    changes_url = urlsplit(changes.url)
    assert changes_url.netloc == PARTITION
    assert changes_url.path.endswith("/production/shared/changes/zone")
    query = parse_qs(changes_url.query)
    assert query["publicAccessAuthToken"] == [ANON]
    assert query["sharing_url_key"] == [LINK]
    zone = json.loads(changes.body or b"")["zones"][0]
    assert zone["zoneID"]["zoneName"] == ZONE_NAME
    assert zone["zoneID"]["ownerRecordName"] == OWNER
    assert zone["resultsLimit"] == 200
    for request in (resolve, changes):
        assert request.method == "POST"
        assert request.headers["content-type"] == "text/plain"
        assert request.timeout == 10.0


# --- sync token ------------------------------------------------------------------------


def test_stored_sync_token_is_sent_and_listing_is_incremental(
    fake_transport: FakeTransport,
) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))

    listing = make(fake_transport).list_changes(STORED)

    assert fake_transport.bodies()[1]["zones"][0]["syncToken"] == "SYNCTOKENSYNTH-1"
    assert listing.complete is False
    assert listing.assets == ()
    assert listing.state.sync_token == "SYNCTOKENSYNTH-1"  # noqa: S105 - synthetic


@pytest.mark.parametrize(
    "rejection",
    [
        ck_response("error_sync_token_rejected"),
        ck_response({"serverErrorCode": "CHANGE_TOKEN_EXPIRED"}, status=400),
        HttpResponse(status=400, headers={}, body=b""),
    ],
    ids=["per-zone BAD_REQUEST", "400 CHANGE_TOKEN_EXPIRED", "400 no code"],
)
def test_rejected_sync_token_falls_back_to_one_full_listing(
    fake_transport: FakeTransport, rejection: HttpResponse
) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, rejection)
    add_full(fake_transport)

    listing = make(fake_transport).list_changes(STORED)

    assert listing.complete is True
    assert len(listing.assets) == 6
    bodies = fake_transport.bodies()
    assert bodies[1]["zones"][0]["syncToken"] == "SYNCTOKENSYNTH-1"
    assert "syncToken" not in bodies[2]["zones"][0]
    assert len(fake_transport.requests) == 4


def test_rejection_inside_a_full_listing_is_unavailable(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_full_page1"))
    add_changes(fake_transport, ck_response("error_sync_token_rejected"))

    with pytest.raises(ProviderUnavailable):
        make(fake_transport).list_changes(ReferenceState())


def test_zone_changed_at_resolve_gives_full_listing(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)
    other_zone = ReferenceState(
        zone_name="SharedCollection-00000000-0000-4000-8000-0000000000bb",
        zone_owner=OWNER,
        partition_host=PARTITION,
        sync_token="SYNCTOKENSYNTH-OTHER",  # noqa: S106 - synthetic
    )

    listing = make(fake_transport).list_changes(other_zone)

    assert listing.complete is True
    assert "syncToken" not in fake_transport.bodies()[1]["zones"][0]


# --- incremental changes ---------------------------------------------------------------


def test_added_asset(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_added"))

    listing = make(fake_transport).list_changes(STORED)

    assert [a.provider_asset_id for a in listing.assets] == [master(10)]
    assert listing.state.sync_token == "SYNCTOKENSYNTH-2"  # noqa: S105 - synthetic


def test_entry_only_change_looks_up_master(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_entry_only"))
    fake_transport.add("POST", "/shared/records/lookup", ck_response("lookup_many"))

    listing = make(fake_transport).list_changes(STORED)

    (asset,) = listing.assets
    assert asset.provider_asset_id == master(1)
    assert asset.orientation == 3
    assert asset.taken_at == D2020 + timedelta(days=200)  # the entry's date wins
    assert asset.rendition.checksum == "SYNTHCHK-0001-JPEGMed"
    lookup = fake_transport.bodies()[2]
    assert lookup["records"] == [{"recordName": master(1)}]
    assert lookup["zoneID"]["zoneName"] == ZONE_NAME


def test_entry_only_change_whose_master_is_gone_is_dropped(
    fake_transport: FakeTransport,
) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_entry_only"))
    fake_transport.add("POST", "/shared/records/lookup", ck_response("lookup_not_found"))

    assert make(fake_transport).list_changes(STORED).assets == ()


def test_master_only_change_keeps_stored_entry_fields(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_master_only"))

    (asset,) = make(fake_transport).list_changes(STORED).assets

    assert asset.provider_asset_id == master(1)
    assert asset.change_tag == "synth-tag-1b"
    assert asset.rendition.checksum == "SYNTHCHK-0001-JPEGMed-v2"
    assert (asset.taken_at, asset.added_at, asset.orientation) == (None, None, None)


def test_deleted_master_is_removed_but_deleted_entry_is_not(
    fake_transport: FakeTransport,
) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_deleted"))

    listing = make(fake_transport).list_changes(STORED)

    assert listing.removed == frozenset({master(2)})
    assert listing.assets == ()


def _flag_removed(record: dict[str, Any], flag: str = "isDeleted") -> None:
    record.setdefault("fields", {})[flag] = {"value": 1, "type": "INT64"}


@pytest.mark.parametrize("flag", ["isDeleted", "isExpunged"])
def test_full_listing_drops_photo_flagged_removed(
    fake_transport: FakeTransport, flag: str
) -> None:
    page1 = ck_fixture("changes_full_page1")
    for record in page1["zones"][0]["records"]:
        if record["recordName"] in (master(1), "00000000-0000-4000-8000-000000000001"):
            _flag_removed(record, flag)
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response(page1))
    add_changes(fake_transport, ck_response("changes_full_page2"))

    listing = make(fake_transport).list_changes(ReferenceState())

    assert sorted(by_id(listing)) == sorted(master(n) for n in (2, 3, 5, 6, 7))
    assert listing.complete is True
    assert master(1) in listing.removed


def test_incremental_master_flagged_removed_is_removed(fake_transport: FakeTransport) -> None:
    page = ck_fixture("changes_master_only")
    _flag_removed(page["zones"][0]["records"][0])
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response(page))

    listing = make(fake_transport).list_changes(STORED)

    assert listing.removed == frozenset({master(1)})
    assert listing.assets == ()


def test_flag_zero_is_not_removed(fake_transport: FakeTransport) -> None:
    page = ck_fixture("changes_master_only")
    record = page["zones"][0]["records"][0]
    record["fields"]["isDeleted"] = {"value": 0, "type": "INT64"}
    record["fields"]["isExpunged"] = {"value": 0, "type": "INT64"}
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response(page))

    listing = make(fake_transport).list_changes(STORED)

    assert listing.removed == frozenset()
    assert [asset.provider_asset_id for asset in listing.assets] == [master(1)]


def test_entry_only_change_whose_master_is_flagged_removed_is_dropped(
    fake_transport: FakeTransport,
) -> None:
    lookup = ck_fixture("lookup_many")
    for record in lookup["records"]:
        _flag_removed(record)
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_entry_only"))
    fake_transport.add("POST", "/shared/records/lookup", ck_response(lookup))

    assert make(fake_transport).list_changes(STORED).assets == ()


def test_lookup_is_batched_by_200(fake_transport: FakeTransport) -> None:
    entry = ck_fixture("changes_entry_only")["zones"][0]["records"][0]
    entries = []
    for n in range(201):
        record = copy.deepcopy(entry)
        record["recordName"] = f"00000000-0000-4000-8000-{n:012x}"
        record["fields"]["masterRef"]["value"]["recordName"] = master(1000 + n)
        entries.append(record)
    page = ck_fixture("changes_none")
    page["zones"][0]["records"] = entries
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response(page))
    fake_transport.add("POST", "/shared/records/lookup", ck_response({"records": []}))
    fake_transport.add("POST", "/shared/records/lookup", ck_response({"records": []}))

    make(fake_transport).list_changes(STORED)

    sizes = [len(body["records"]) for body in fake_transport.bodies()[2:]]
    assert sizes == [200, 1]


# --- anonymous token -------------------------------------------------------------------


def test_token_reused_until_18_minutes(fake_transport: FakeTransport) -> None:
    clock = Clock()
    provider = make(fake_transport, clock)

    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))
    provider.list_changes(STORED)

    clock.now += 17 * 60
    add_changes(fake_transport, ck_response("changes_none"))
    provider.list_changes(STORED)

    clock.now += 60  # 18 minutes after the resolve
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))
    provider.list_changes(STORED)

    assert [p.rsplit("/", 1)[-1] for p in fake_transport.paths()] == [
        "resolve",
        "zone",
        "zone",
        "resolve",
        "zone",
    ]


def test_401_renews_token_once_and_retries(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("error_auth_failed", status=401))
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))

    listing = make(fake_transport).list_changes(STORED)

    assert listing.complete is False
    assert len(fake_transport.requests) == 4


def test_second_401_raises_token_expired(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("error_auth_failed", status=401))
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("error_auth_failed", status=401))

    with pytest.raises(TokenExpired) as caught:
        make(fake_transport).list_changes(STORED)

    assert caught.value.status == 401
    assert caught.value.server_error_code == "AUTHENTICATION_FAILED"


# --- throttling and errors -------------------------------------------------------------


def _http_date(seconds_from_now: int) -> str:
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds_from_now), usegmt=True)


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (ck_response("error_throttled", status=429), 120.0),
        (ck_response("error_try_again_later", status=503), 60.0),
        (ck_response({}, status=503, headers={"retry-after": "30"}), 30.0),
        (HttpResponse(status=429, headers={}, body=b""), 3600.0),
        (ck_response({"serverErrorCode": "THROTTLED"}, status=400), 3600.0),
    ],
    ids=["body retryAfter", "TRY_AGAIN_LATER", "header seconds", "429 default", "code default"],
)
def test_throttled_retry_after(
    fake_transport: FakeTransport, response: HttpResponse, expected: float
) -> None:
    add_resolve(fake_transport, response)

    with pytest.raises(Throttled) as caught:
        make(fake_transport).list_changes(STORED)

    assert caught.value.retry_after == expected


def test_throttled_retry_after_from_http_date(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(
        fake_transport, ck_response({}, status=503, headers={"retry-after": _http_date(600)})
    )

    with pytest.raises(Throttled) as caught:
        make(fake_transport).list_changes(STORED)

    assert 590 <= caught.value.retry_after <= 600


def test_503_without_retry_after_is_unavailable(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response({}, status=503))

    with pytest.raises(ProviderUnavailable) as caught:
        make(fake_transport).list_changes(STORED)

    assert caught.value.status == 503


def test_partition_host_outside_icloud_is_refused(fake_transport: FakeTransport) -> None:
    body = ck_fixture("resolve_ok")
    body["results"][0]["anonymousPublicAccess"]["databasePartition"] = "https://p00.example.com"
    add_resolve(fake_transport, ck_response(body))

    with pytest.raises(ProviderUnavailable, match="partition host not allowed"):
        make(fake_transport).list_changes(STORED)

    assert len(fake_transport.requests) == 1  # no changes/zone request was made


@pytest.mark.parametrize("field", ["anonymousPublicAccess", "zoneID"])
def test_resolve_missing_field_is_unexpected_shape(
    fake_transport: FakeTransport, field: str
) -> None:
    body = ck_fixture("resolve_ok")
    del body["results"][0][field]
    add_resolve(fake_transport, ck_response(body))

    with pytest.raises(ProviderUnavailable, match="unexpected response shape"):
        make(fake_transport).list_changes(STORED)


def test_master_missing_dimensions_is_unexpected_shape(fake_transport: FakeTransport) -> None:
    page = ck_fixture("changes_added")
    del page["zones"][0]["records"][0]["fields"]["resOriginalWidth"]
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response(page))

    with pytest.raises(ProviderUnavailable, match="unexpected response shape"):
        make(fake_transport).list_changes(STORED)


def test_endless_paging_stops(
    fake_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("frameflow.providers.cloudkit.MAX_PAGES", 2)
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_full_page1"))
    add_changes(fake_transport, ck_response("changes_full_page1"))

    with pytest.raises(ProviderUnavailable, match="too many pages"):
        make(fake_transport).list_changes(ReferenceState())


# --- what never leaves the adapter -----------------------------------------------------


def test_listing_holds_no_url_key_or_encrypted_value(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_full(fake_transport)

    listing = make(fake_transport).list_changes(ReferenceState())

    dumped = json.dumps([asdict(a) for a in listing.assets], default=str)
    for marker in ("SIGNEDURLSYNTH", "SYNTHWRAP", "SYNTHREF", "SYNTHENC", "00000000-0000-4000"):
        assert marker not in dumped  # no URL, key, encrypted value or entry name
    for marker in ("SIGNEDURLSYNTH", "SYNTHWRAP", "SYNTHREF", "SYNTHENC"):
        assert marker not in repr(listing)
    assert "SynthMaster" not in repr(listing)
    assert "SYNCTOKENSYNTH" not in repr(listing)
    assert OWNER not in repr(listing)


def test_state_json_round_trip_and_repr() -> None:
    assert ReferenceState.from_json(STORED.to_json()) == STORED
    assert ReferenceState.from_json(None) == ReferenceState()
    assert ReferenceState.from_json("") == ReferenceState()
    assert "SYNCTOKENSYNTH" not in repr(STORED)
    assert OWNER not in repr(STORED)
    with pytest.raises(ValueError, match="JSON object"):
        ReferenceState.from_json("[]")
    with pytest.raises(ValueError, match="sync_token"):
        ReferenceState.from_json('{"sync_token": 5}')


def test_request_repr_hides_url_and_body() -> None:
    request = HttpRequest(method="POST", url=f"https://x.icloud.com/?k={LINK}", body=b"secret")

    assert LINK not in repr(request)
    assert "secret" not in repr(request)


def test_provider_repr_and_empty_link_token() -> None:
    assert LINK not in repr(CloudKitProvider("lib-synth", LINK, transport=FakeTransport()))
    with pytest.raises(ValueError, match="must not be empty") as caught:
        CloudKitProvider("lib-synth", "   ", transport=FakeTransport())
    assert "   " not in str(caught.value)


def test_default_transport_cannot_reach_the_network() -> None:
    provider = CloudKitProvider("lib-synth", LINK)

    with pytest.raises(RuntimeError, match="network blocked"):
        provider.list_changes(ReferenceState())
    with pytest.raises(RuntimeError, match="network blocked"):
        provider.fetch_rendition(master(1))


# --- fetch_rendition (RM3b, plan 2.4) --------------------------------------------------


def add_lookup(transport: FakeTransport, response: HttpResponse | BaseException) -> None:
    transport.add("POST", "/shared/records/lookup", response)


def add_download(transport: FakeTransport, response: HttpResponse | BaseException) -> None:
    transport.add("GET", "/photo.jpg", response)


def lookup_body(mutate: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """lookup_one with the master's fields changed by mutate."""

    body = ck_fixture("lookup_one")
    if mutate is not None:
        mutate(body["records"][0]["fields"])
    return body


def resigned(name: str = "lookup_one") -> HttpResponse:
    """A lookup whose download URLs were signed again."""

    text = json.dumps(ck_fixture(name)).replace("/B/SIGNEDURLSYNTH", "/B2/SIGNEDURLSYNTH")
    return ck_response(json.loads(text))


def downloads(transport: FakeTransport) -> list[HttpRequest]:
    return [r for r in transport.requests if r.method == "GET"]


def test_fetch_rendition_returns_the_jpeg_bytes(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    image = ck_jpeg((200, 30, 30))
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image(image))

    data = make(fake_transport).fetch_rendition(master(1))

    assert data == image
    with Image.open(io.BytesIO(data)) as decoded:
        assert decoded.format == "JPEG"
    assert fake_transport.bodies()[1] == {
        "records": [{"recordName": master(1)}],
        "zoneID": ck_fixture("resolve_ok")["results"][0]["zoneID"],
    }
    (get,) = downloads(fake_transport)
    assert get.url == f"{CDN}/B/SIGNEDURLSYNTH-0001-JPEGMed/photo.jpg?o=SYNTH&e=0"
    assert get.body is None
    assert get.max_bytes == DOWNLOAD_MAX_BYTES == 64 * 1024 * 1024
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "rendition=resJPEGMed" in logged
    assert master(1) not in logged
    assert "SynthMaster" not in logged


def test_download_sends_no_credentials(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image())

    make(fake_transport).fetch_rendition(master(1))

    lookup, get = fake_transport.requests[1], downloads(fake_transport)[0]
    assert ANON in lookup.url  # the API call carries the anonymous token ...
    sent = get.url + json.dumps(dict(get.headers))
    for secret in (LINK, ANON, "sharing_url_key", "publicAccessAuthToken"):
        assert secret not in sent  # ... the download carries none
    assert {name.lower() for name in get.headers} == {"user-agent"}


@pytest.mark.parametrize(
    ("removed", "expected"),
    [
        ((), "JPEGMed"),
        (("resJPEGMedRes",), "JPEGLarge"),
        (("resJPEGMedRes", "resJPEGLargeRes"), "Original"),
    ],
)
def test_fetch_chooses_the_rendition_listing_chooses(
    fake_transport: FakeTransport, removed: tuple[str, ...], expected: str
) -> None:
    def drop(fields: dict[str, Any]) -> None:
        for name in removed:
            del fields[name]

    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response(lookup_body(drop)))
    add_download(fake_transport, ck_image())

    make(fake_transport).fetch_rendition(master(1))

    assert f"SIGNEDURLSYNTH-0001-{expected}/photo.jpg" in downloads(fake_transport)[0].url


def test_fetch_master_without_rendition_is_gone(fake_transport: FakeTransport) -> None:
    def drop(fields: dict[str, Any]) -> None:
        for name in ("resJPEGMedRes", "resJPEGLargeRes", "resOriginalRes"):
            del fields[name]

    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response(lookup_body(drop)))

    with pytest.raises(RenditionGone):
        make(fake_transport).fetch_rendition(master(1))

    assert downloads(fake_transport) == []


def test_fetch_410_looks_up_once_more_and_downloads_again(fake_transport: FakeTransport) -> None:
    image = ck_jpeg((10, 200, 10))
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, HttpResponse(410, {}, b""))
    add_lookup(fake_transport, resigned())
    add_download(fake_transport, ck_image(image))

    assert make(fake_transport).fetch_rendition(master(1)) == image

    first, second = downloads(fake_transport)
    assert "/B/SIGNEDURLSYNTH" in first.url
    assert "/B2/SIGNEDURLSYNTH" in second.url  # the fresh URL, not the stale one


def test_fetch_410_twice_is_gone(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    for _ in range(2):
        add_lookup(fake_transport, ck_response("lookup_one"))
        add_download(fake_transport, HttpResponse(410, {}, b""))

    with pytest.raises(RenditionGone) as caught:
        make(fake_transport).fetch_rendition(master(1))

    assert caught.value.status == 410
    assert len(fake_transport.requests) == 5  # resolve + (lookup, GET) x 2, no third try


def test_fetch_master_not_found_is_gone(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_not_found"))

    with pytest.raises(RenditionGone) as caught:
        make(fake_transport).fetch_rendition(master(1))

    assert caught.value.server_error_code == "NOT_FOUND"
    assert downloads(fake_transport) == []


def test_fetch_deleted_master_is_gone(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(
        fake_transport, ck_response({"records": [{"recordName": master(1), "deleted": True}]})
    )

    with pytest.raises(RenditionGone):
        make(fake_transport).fetch_rendition(master(1))


def test_fetch_master_flagged_removed_is_gone(fake_transport: FakeTransport) -> None:
    record = ck_fixture("lookup_one")["records"][0]
    _flag_removed(record, "isExpunged")
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response({"records": [record]}))

    with pytest.raises(RenditionGone):
        make(fake_transport).fetch_rendition(master(1))

    assert downloads(fake_transport) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"records": []},
        {"records": [{"recordName": master(2)}, {"recordName": master(3)}]},
        {"records": [{"recordName": master(1), "recordType": "CPLAsset", "fields": {}}]},
    ],
    ids=["no records key", "no records", "other names", "not a master"],
)
def test_fetch_lookup_of_unexpected_shape_is_unavailable(
    fake_transport: FakeTransport, body: dict[str, Any]
) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response(body))

    with pytest.raises(ProviderUnavailable, match="unexpected response shape"):
        make(fake_transport).fetch_rendition(master(1))


def test_fetch_url_without_placeholder_is_unexpected_shape(fake_transport: FakeTransport) -> None:
    def plain(fields: dict[str, Any]) -> None:
        fields["resJPEGMedRes"]["value"]["downloadURL"] = f"{CDN}/B/SIGNEDURLSYNTH-0001/x.jpg"

    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response(lookup_body(plain)))

    with pytest.raises(ProviderUnavailable, match="unexpected response shape"):
        make(fake_transport).fetch_rendition(master(1))


def test_fetch_401_on_lookup_renews_once_and_retries(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("error_auth_failed", status=401))
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image())

    assert make(fake_transport).fetch_rendition(master(1))
    assert len(fake_transport.requests) == 5


def test_fetch_second_401_on_lookup_is_token_expired(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("error_auth_failed", status=401))
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("error_auth_failed", status=401))

    with pytest.raises(TokenExpired):
        make(fake_transport).fetch_rendition(master(1))

    assert downloads(fake_transport) == []


def test_fetch_reuses_the_token_listing_resolved(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_changes(fake_transport, ck_response("changes_none"))
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image())
    provider = make(fake_transport)

    provider.list_changes(STORED)
    provider.fetch_rendition(master(1))

    assert [p.rsplit("/", 1)[-1] for p in fake_transport.paths()] == [
        "resolve",
        "zone",
        "lookup",
        "photo.jpg",
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://cvws.icloud-content.com/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "https://cvws.icloud-content.com:8443/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "https://cvws.icloud-content.com.evil.example/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "https://evilicloud-content.com/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "https://ckdatabasews.icloud.com/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "https://evil.example.com/B/SIGNEDURLSYNTH-0001/${f}?o=SYNTH",
        "ftp://cvws.icloud-content.com/B/SIGNEDURLSYNTH-0001/${f}",
        "https://cvws.icloud-content.com:notaport/B/SIGNEDURLSYNTH-0001/${f}",
    ],
    ids=[
        "http",
        "port 8443",
        "suffix then other domain",
        "no dot before suffix",
        "API host",
        "other host",
        "ftp",
        "bad port",
    ],
)
def test_download_host_outside_the_cdn_is_refused_before_any_request(
    fake_transport: FakeTransport, url: str
) -> None:
    def elsewhere(fields: dict[str, Any]) -> None:
        fields["resJPEGMedRes"]["value"]["downloadURL"] = url

    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response(lookup_body(elsewhere)))

    with pytest.raises(ProviderUnavailable, match="download host not allowed"):
        make(fake_transport).fetch_rendition(master(1))

    assert downloads(fake_transport) == []


def test_download_redirect_off_the_cdn_is_refused(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, TransportError("redirect refused"))

    with pytest.raises(ProviderUnavailable, match="download host not allowed"):
        make(fake_transport).fetch_rendition(master(1))


def test_default_download_transport_follows_redirects_only_to_the_cdn() -> None:
    provider = CloudKitProvider("lib-synth", LINK)
    api, download = provider._transport, provider._download_transport

    assert isinstance(api, UrllibTransport)
    assert isinstance(download, UrllibTransport)
    assert download is not api

    def suffixes(transport: UrllibTransport) -> list[tuple[str, ...]]:
        handlers = transport._opener.handlers  # type: ignore[attr-defined]
        return [h._suffixes for h in handlers if isinstance(h, cloudkit._AllowlistRedirectHandler)]

    assert suffixes(download) == [(".icloud-content.com",)]
    assert suffixes(api) == [(".icloud.com",)]


def test_download_over_the_cap_is_unavailable(
    fake_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloudkit, "DOWNLOAD_MAX_BYTES", 100)
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image(b"\xff" * 101))

    with pytest.raises(ProviderUnavailable, match="over the size cap"):
        make(fake_transport).fetch_rendition(master(1))

    assert downloads(fake_transport)[0].max_bytes == 100  # the transport stops reading too


def test_download_cut_off_by_the_transport_cap_is_unavailable(
    fake_transport: FakeTransport,
) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, TransportError("response too large"))

    with pytest.raises(ProviderUnavailable, match="over the size cap"):
        make(fake_transport).fetch_rendition(master(1))


def test_download_of_exactly_the_cap_is_returned(
    fake_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cloudkit, "DOWNLOAD_MAX_BYTES", 100)
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image(b"\xff" * 100))

    assert len(make(fake_transport).fetch_rendition(master(1))) == 100


def test_empty_download_is_unavailable(fake_transport: FakeTransport) -> None:
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response("lookup_one"))
    add_download(fake_transport, ck_image(b""))

    with pytest.raises(ProviderUnavailable, match="empty response"):
        make(fake_transport).fetch_rendition(master(1))


def test_fetch_rendition_needs_an_id() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        CloudKitProvider("lib-synth", LINK, transport=FakeTransport()).fetch_rendition("")


THROTTLE_BODY = ck_fixture("error_throttled")
FETCH_FAILURES: dict[str, tuple[HttpResponse | BaseException, type[ReferenceProviderError], float]]
FETCH_FAILURES = {
    "429 with body": (ck_response("error_throttled", status=429), Throttled, 120.0),
    "429 with header": (HttpResponse(429, {"retry-after": "90"}, b"<html>"), Throttled, 90.0),
    "429 bare": (HttpResponse(429, {}, b""), Throttled, 3600.0),
    "THROTTLED code": (ck_response("error_throttled", status=503), Throttled, 120.0),
    "503 retryAfter body": (ck_response("error_try_again_later", status=503), Throttled, 60.0),
    "503 Retry-After header": (HttpResponse(503, {"retry-after": "45"}, b""), Throttled, 45.0),
    "503 no retryAfter": (HttpResponse(503, {}, b"<html>"), ProviderUnavailable, 0),
    "500": (HttpResponse(500, {}, b"<html>"), ProviderUnavailable, 0),
    "502": (HttpResponse(502, {}, b"<html>"), ProviderUnavailable, 0),
    "403": (HttpResponse(403, {}, b""), ProviderUnavailable, 0),
    "network error": (TransportError("network error"), ProviderUnavailable, 0),
    "timeout": (TransportError("timeout"), ProviderUnavailable, 0),
    "TimeoutError": (TimeoutError("timed out"), ProviderUnavailable, 0),
    "OSError": (OSError("connection reset"), ProviderUnavailable, 0),
}


@pytest.mark.parametrize("stage", ["lookup", "download"])
@pytest.mark.parametrize("kind", list(FETCH_FAILURES))
def test_fetch_error_mapping(fake_transport: FakeTransport, stage: str, kind: str) -> None:
    response, expected, retry_after = FETCH_FAILURES[kind]
    add_resolve(fake_transport)
    if stage == "lookup":
        add_lookup(fake_transport, response)
    else:
        add_lookup(fake_transport, ck_response("lookup_one"))
        add_download(fake_transport, response)

    with pytest.raises(expected) as caught:
        make(fake_transport).fetch_rendition(master(1))

    assert type(caught.value) is expected  # not retried, not mapped to RenditionGone
    if isinstance(caught.value, Throttled):
        assert caught.value.retry_after == pytest.approx(retry_after)
    if "timeout" in kind.lower():
        assert "timeout" in str(caught.value)


def test_fetch_record_level_throttle_is_throttled(fake_transport: FakeTransport) -> None:
    record = {"recordName": master(1), "serverErrorCode": "THROTTLED", "retryAfter": 30}
    add_resolve(fake_transport)
    add_lookup(fake_transport, ck_response({"records": [record]}))

    with pytest.raises(Throttled) as caught:
        make(fake_transport).fetch_rendition(master(1))

    assert caught.value.retry_after == 30.0


# --- redaction proof (plan section 4) --------------------------------------------------

LEAKY_URL = (
    f"https://p00-ckdatabasews.icloud.com/x?sharing_url_key={LINK}"
    f"&publicAccessAuthToken={ANON} https://cvws.icloud-content.com/B/SIGNEDURLSYNTH/${{f}}"
)
LEAKY_BODY = {"serverErrorCode": "INTERNAL_ERROR", "reason": f"{LEAKY_URL} {LINK} {ANON}"}

Script = Callable[[FakeTransport], None]


def _success(t: FakeTransport) -> None:
    add_resolve(t)
    add_full(t)


def _retry_401(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response("error_auth_failed", status=401))
    add_resolve(t)
    add_changes(t, ck_response("changes_none"))


def _twice_401(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response("error_auth_failed", status=401))
    add_resolve(t)
    add_changes(t, ck_response("error_auth_failed", status=401))


def _throttled_429(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response("error_throttled", status=429))


def _unavailable_503(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response("error_try_again_later", status=503))


def _server_500(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response(LEAKY_BODY, status=500))


def _network_error(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, TransportError(f"connect failed {LEAKY_URL}"))


def _os_error(t: FakeTransport) -> None:
    add_resolve(t, OSError(f"connect failed {LEAKY_URL}"))  # type: ignore[arg-type]


def _malformed(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, HttpResponse(200, {}, f"not json {LEAKY_URL}".encode()))


def _revoked(t: FakeTransport) -> None:
    # No bare anonymous token here: resolve is where the adapter first learns it.
    body = {"serverErrorCode": "NOT_FOUND", "reason": f"{LEAKY_URL} {LINK}"}
    add_resolve(t, ck_response(body, status=404))


def _host_refused(t: FakeTransport) -> None:
    body = ck_fixture("resolve_ok")
    body["results"][0]["anonymousPublicAccess"]["databasePartition"] = LEAKY_URL.replace(
        "p00-ckdatabasews.icloud.com", "evil.example.com"
    )
    add_resolve(t, ck_response(body))


def _entry_lookup(t: FakeTransport) -> None:
    add_resolve(t)
    add_changes(t, ck_response("changes_entry_only"))
    t.add("POST", "/shared/records/lookup", ck_response(LEAKY_BODY, status=500))


SIGNED = f"{CDN}/B/SIGNEDURLSYNTH-0001-JPEGMed/photo.jpg?o=SYNTH&e=0"


def _fetch_success(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, ck_image())


def _fetch_410_then_success(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, HttpResponse(410, {}, f"gone {SIGNED}".encode()))
    add_lookup(t, resigned())
    add_download(t, ck_image())


def _fetch_410_twice(t: FakeTransport) -> None:
    add_resolve(t)
    for _ in range(2):
        add_lookup(t, ck_response("lookup_one"))
        add_download(t, ck_response({"reason": f"gone {SIGNED} {LINK} {ANON}"}, status=410))


def _fetch_not_found(t: FakeTransport) -> None:
    body = ck_fixture("lookup_not_found")
    body["records"][0]["reason"] = f"{LEAKY_URL} {LINK} {ANON}"
    add_resolve(t)
    add_lookup(t, ck_response(body))


def _fetch_401_on_lookup(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("error_auth_failed", status=401))
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, ck_image())


def _fetch_401_twice(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("error_auth_failed", status=401))
    add_resolve(t)
    add_lookup(t, ck_response("error_auth_failed", status=401))


def _fetch_timeout(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, TransportError(f"timeout reading {SIGNED}"))


def _fetch_timeout_error(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, TimeoutError(f"timed out {SIGNED}"))


def _fetch_host_refused(t: FakeTransport) -> None:
    def elsewhere(fields: dict[str, Any]) -> None:
        url = fields["resJPEGMedRes"]["value"]["downloadURL"]
        fields["resJPEGMedRes"]["value"]["downloadURL"] = url.replace(
            "cvws.icloud-content.com", "evil.example.com"
        )

    add_resolve(t)
    add_lookup(t, ck_response(lookup_body(elsewhere)))


def _fetch_over_cap(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, ck_image(b"\xff" * (DOWNLOAD_MAX_BYTES + 1)))


def _fetch_download_500(t: FakeTransport) -> None:
    add_resolve(t)
    add_lookup(t, ck_response("lookup_one"))
    add_download(t, ck_response(LEAKY_BODY, status=500))


FETCH_SCENARIOS: dict[str, Script] = {
    "success": _fetch_success,
    "410 then success": _fetch_410_then_success,
    "410 twice": _fetch_410_twice,
    "lookup NOT_FOUND": _fetch_not_found,
    "401 on lookup then retry": _fetch_401_on_lookup,
    "401 twice on lookup": _fetch_401_twice,
    "download timeout with signed URL": _fetch_timeout,
    "download TimeoutError with signed URL": _fetch_timeout_error,
    "download host refused": _fetch_host_refused,
    "over cap": _fetch_over_cap,
    "download 500 leaky body": _fetch_download_500,
}

SCENARIOS: dict[str, Script] = {
    "success": _success,
    "401 then retry": _retry_401,
    "401 twice": _twice_401,
    "429": _throttled_429,
    "503 retryAfter": _unavailable_503,
    "500 leaky body": _server_500,
    "network error with URL": _network_error,
    "OSError with URL": _os_error,
    "malformed JSON": _malformed,
    "revoked": _revoked,
    "host refused": _host_refused,
    "lookup 500": _entry_lookup,
}


CASES = [("list", name) for name in SCENARIOS] + [("fetch", name) for name in FETCH_SCENARIOS]
NO_ERROR = {
    ("list", "success"),
    ("list", "401 then retry"),
    ("fetch", "success"),
    ("fetch", "410 then success"),
    ("fetch", "401 on lookup then retry"),
}


def _assert_clean(text: str, where: str) -> None:
    for marker in (*MARKERS, "SynthMaster"):  # secrets, and no record name either
        assert marker not in text, f"{marker} leaked in {where}"


@pytest.mark.parametrize(("call", "scenario"), CASES, ids=[f"{c}: {n}" for c, n in CASES])
def test_no_secret_in_logs_or_exceptions(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture, call: str, scenario: str
) -> None:
    caplog.set_level(logging.DEBUG)
    provider = make(fake_transport)

    error: ReferenceProviderError | None = None
    try:
        if call == "list":
            SCENARIOS[scenario](fake_transport)
            provider.list_changes(STORED if scenario != "success" else ReferenceState())
        else:
            FETCH_SCENARIOS[scenario](fake_transport)
            provider.fetch_rendition(master(1))
    except ReferenceProviderError as exc:
        error = exc

    assert caplog.records, "the adapter logged nothing"
    for record in caplog.records:
        _assert_clean(record.getMessage(), "log message")
        _assert_clean(str(record.args), "log args")
        if record.exc_info:
            _assert_clean(logging.Formatter().formatException(record.exc_info), "log exc_info")
    if (call, scenario) in NO_ERROR:
        assert error is None
        return
    assert error is not None
    _assert_clean(str(error), "str(exc)")
    _assert_clean(repr(error), "repr(exc)")
    _assert_clean("".join(traceback.format_exception(error)), "traceback")
    assert error.__cause__ is None
