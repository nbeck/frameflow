"""CloudKitProvider listing (RM3a, issue #141). All data is synthetic; no network is used."""

from __future__ import annotations

import copy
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

from conftest import FakeTransport, ck_fixture, ck_response
from frameflow.providers import (
    CloudKitProvider,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceProviderError,
    ReferenceState,
    Throttled,
    TokenExpired,
)
from frameflow.providers.cloudkit import HttpRequest, HttpResponse, TransportError

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("cloudkit_no_network")]

LINK = "LINKTOKENSYNTH-0123456789abcdef"
ANON = "ANONTOKENSYNTH0001"
ZONE_NAME = "SharedCollection-00000000-0000-4000-8000-0000000000aa"
OWNER = "_synthetic_owner"
PARTITION = "p00-ckdatabasews.icloud.com"
D2020 = datetime(2020, 1, 1, tzinfo=UTC)
MARKERS = ("LINKTOKENSYNTH", "ANONTOKENSYNTH", "SIGNEDURLSYNTH")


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


def test_fetch_rendition_is_not_built_yet() -> None:
    provider = CloudKitProvider("lib-synth", LINK, transport=FakeTransport())

    with pytest.raises(NotImplementedError):
        provider.fetch_rendition(master(1))


def test_default_transport_cannot_reach_the_network() -> None:
    provider = CloudKitProvider("lib-synth", LINK)

    with pytest.raises(RuntimeError, match="network blocked"):
        provider.list_changes(ReferenceState())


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


def _assert_clean(text: str, where: str) -> None:
    for marker in MARKERS:
        assert marker not in text, f"{marker} leaked in {where}"


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_no_secret_in_logs_or_exceptions(
    fake_transport: FakeTransport, caplog: pytest.LogCaptureFixture, scenario: str
) -> None:
    caplog.set_level(logging.DEBUG)
    SCENARIOS[scenario](fake_transport)
    state = STORED if scenario != "success" else ReferenceState()

    error: ReferenceProviderError | None = None
    try:
        make(fake_transport).list_changes(state)
    except ReferenceProviderError as exc:
        error = exc

    assert caplog.records, "the adapter logged nothing"
    for record in caplog.records:
        _assert_clean(record.getMessage(), "log message")
        _assert_clean(str(record.args), "log args")
        if record.exc_info:
            _assert_clean(logging.Formatter().formatException(record.exc_info), "log exc_info")
    if scenario in ("success", "401 then retry"):
        assert error is None
        return
    assert error is not None
    _assert_clean(str(error), "str(exc)")
    _assert_clean(repr(error), "repr(exc)")
    _assert_clean("".join(traceback.format_exception(error)), "traceback")
    assert error.__cause__ is None
