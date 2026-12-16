"""Reference provider contract: listing and fetch (RM3a/RM3b, issue #141, ADR-0013).

Both providers run it: "ck" (CloudKit) and "ss" (legacy shared albums, issue #157).

Every ReferenceProvider must meet these rules. Each provider supplies a harness
that scripts its own transport; the assertions are the same for all of them.

- empty library: a complete listing with no assets and no removals;
- new asset: it appears with a stable provider_asset_id and a rendition;
- metadata update: the same ID comes back with the new change tag and rendition;
- asset removed: its ID is in `removed` (incremental), or it is absent (complete listing);
- unchanged album: nothing is removed. The listing is incomplete with no assets ("ck"), or
  complete with every stored ID ("ss");
- duplicate content: one asset per provider ID, and IDs stay the same across listings
  even when download URLs are re-signed;
- fetch: the ID and the checksum the listing stored are enough, and a fetch never lists;
- download failure: a rendition gone twice (with one fresh lookup between) raises
  RenditionGone in exactly 4 requests; a photo no longer in the album raises RenditionGone;
- retry: one recoverable refusal is retried once and the call succeeds, when listing and
  when fetching;
- provider unavailable: every failure raises a ReferenceProviderError subclass.

Two flags say where providers differ. `incremental`: a stored sync token gives only what
changed ("ck"); otherwise every poll lists the album whole, removal is absence and no sync
token is kept ("ss": it never sends a streamCtag, ADR-0013).
`has_credential`: the retry is a rejected credential renewed once ("ck"); otherwise it is a
partition move followed once ("ss").

All data is synthetic; image bytes are a JPEG built in memory. No network is used.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any

import pytest

from conftest import (
    FakeTransport,
    ck_fixture,
    ck_image,
    ck_jpeg,
    ck_response,
    ss_fixture,
    ss_response,
)
from frameflow.providers import (
    CloudKitProvider,
    LinkRevoked,
    ProviderUnavailable,
    ReferenceAsset,
    ReferenceListing,
    ReferenceProvider,
    ReferenceProviderError,
    ReferenceState,
    RenditionGone,
    SharedStreamsProvider,
    Throttled,
)
from frameflow.providers.cloudkit import HttpResponse, TransportError

pytestmark = [
    pytest.mark.contract,
    pytest.mark.usefixtures("cloudkit_no_network", "sharedstreams_no_network"),
]

STORED = ReferenceState(
    zone_name="SharedCollection-00000000-0000-4000-8000-0000000000aa",
    zone_owner="_synthetic_owner",
    partition_host="p00-ckdatabasews.icloud.com",
    sync_token="SYNCTOKENSYNTH-1",  # noqa: S106 - synthetic
)

# A legacy album token of the real shape (63 letters and digits, "_", 14 more): host p28.
SS_LINK = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
SS_MOVED_HOST = "p42-sharedstreams.icloud.com"  # the host tests/fixtures/.../moved.json names
# State an earlier build stored, streamCtag included: the provider must ignore that value.
SS_STORED = ReferenceState(
    partition_host="p28-sharedstreams.icloud.com",
    sync_token="SYNTH-CTAG-0001",  # noqa: S106 - synthetic
)

Answer = HttpResponse | BaseException
NOT_JSON = HttpResponse(200, {}, b"{not json")

# What a rendition download can answer, and the error it must become. Both providers
# download with a plain GET, so both use these.
DOWNLOAD_FAILURES: dict[str, tuple[Answer, type[ReferenceProviderError]]] = {
    "download server error (500)": (HttpResponse(500, {}, b""), ProviderUnavailable),
    "download network error": (TransportError("network error"), ProviderUnavailable),
    "download timeout": (TransportError("timeout"), ProviderUnavailable),
    "download throttled (429)": (HttpResponse(429, {"retry-after": "60"}, b""), Throttled),
    "download throttled (503 Retry-After)": (
        HttpResponse(503, {"retry-after": "60"}, b""),
        Throttled,
    ),
    "download over the size cap": (TransportError("response too large"), ProviderUnavailable),
}


class CloudKitHarness:
    """Scripts a FakeTransport for CloudKitProvider."""

    incremental = True
    has_credential = True
    listing_path = "/changes/zone"
    failures = (
        "link not found (404)",
        "link not found (code)",
        "link needs login",
        "server error (500)",
        "bad gateway (502)",
        "network error",
        "timeout",
        "malformed JSON",
        "throttled (429)",
        "throttled (503 retryAfter)",
        "album gone (ZONE_NOT_FOUND)",
    )
    fetch_failures = (
        "lookup server error (500)",
        "lookup throttled (429)",
        "lookup timeout",
        *DOWNLOAD_FAILURES,
    )

    def __init__(self, transport: FakeTransport) -> None:
        self.transport = transport
        self.provider: ReferenceProvider = CloudKitProvider(
            "lib-synth", "LINKTOKENSYNTH-contract", transport=transport
        )
        self.stored = STORED
        self.new_id = "SynthMaster0010+AAAAAAAA/AAA"
        self.updated_id = "SynthMaster0001+AAAAAAAA/AAA"
        self.removed_id = "SynthMaster0002+AAAAAAAA/AAA"
        self.not_in_album_id = "SynthMaster0008+AAAAAAAA/AAA"
        self.fetch_id = "SynthMaster0001+AAAAAAAA/AAA"
        self.fetch_checksum = "SYNTHCHK-0001-JPEGMed"  # as listed; "ck" does not need it
        self.stored_ids: tuple[str, ...] = tuple(  # what full() lists
            f"SynthMaster{n:04d}+AAAAAAAA/AAA" for n in (1, 2, 3, 5, 6, 7)
        )
        self.duplicate_ids: tuple[str, ...] = ()  # the fixtures hold no same-checksum pair
        self.image = ck_jpeg((90, 160, 60))
        self._resolved = False

    def requests(self) -> int:
        return len(self.transport.requests)

    def ready(self) -> None:
        """Run one empty listing, so the provider holds a credential before a fetch."""

        self.empty()
        self.provider.list_changes(ReferenceState())

    def _resolve(self, response: HttpResponse | BaseException | None = None) -> None:
        """Script a resolve; the provider reuses its token, so only the first is sent."""

        if response is None and self._resolved:
            return
        self._resolved = response is None
        self.transport.add("POST", "/records/resolve", response or ck_response("resolve_ok"))

    def _changes(self, response: HttpResponse | BaseException) -> None:
        self.transport.add("POST", "/changes/zone", response)

    def empty(self) -> None:
        self._resolve()
        self._changes(ck_response("changes_empty"))

    def full(self, resigned: bool = False) -> None:
        self._resolve()
        for name in ("changes_full_page1", "changes_full_page2"):
            body = ck_fixture(name)
            if resigned:
                text = json.dumps(body).replace("SIGNEDURLSYNTH", "SIGNEDURLSYNTH-RESIGNED")
                body = json.loads(text)
            self._changes(ck_response(body))

    def added(self) -> None:
        self._resolve()
        self._changes(ck_response("changes_added"))

    def updated(self) -> None:
        self._resolve()
        self._changes(ck_response("changes_master_only"))

    def removed(self) -> None:
        self._resolve()
        self._changes(ck_response("changes_deleted"))

    def unchanged(self) -> None:
        self._resolve()
        self._changes(ck_response("changes_none"))

    def duplicates(self) -> None:
        self.full()

    def retry_once(self) -> None:
        self._resolve()
        self._changes(ck_response("error_auth_failed", status=401))
        self.transport.add("POST", "/records/resolve", ck_response("resolve_ok"))
        self._changes(ck_response("changes_none"))

    def _lookup(self, response: HttpResponse | BaseException) -> None:
        self.transport.add("POST", "/records/lookup", response)

    def _download(self, response: HttpResponse | BaseException) -> None:
        self.transport.add("GET", "/photo.jpg", response)

    def fetch_ok(self) -> None:
        self._resolve()
        self._lookup(ck_response("lookup_one"))
        self._download(ck_image(self.image))

    def fetch_gone_twice(self) -> None:
        self._resolve()
        for _ in range(2):
            self._lookup(ck_response("lookup_one"))
            self._download(HttpResponse(410, {}, b""))

    def fetch_not_in_album(self) -> None:
        self._resolve()
        self._lookup(ck_response("lookup_not_found"))

    def fetch_retry_once(self) -> None:
        self._resolve()
        self._lookup(ck_response("error_auth_failed", status=401))
        self.transport.add("POST", "/records/resolve", ck_response("resolve_ok"))
        self._lookup(ck_response("lookup_one"))
        self._download(ck_image(self.image))

    def fetch_failure(self, kind: str) -> type[ReferenceProviderError]:
        """Script one fetch failure; return the error type the provider must raise."""

        self._resolve()
        on_lookup: dict[str, tuple[HttpResponse | BaseException, type[ReferenceProviderError]]]
        on_lookup = {
            "lookup server error (500)": (ck_response({}, status=500), ProviderUnavailable),
            "lookup throttled (429)": (ck_response("error_throttled", status=429), Throttled),
            "lookup timeout": (TransportError("timeout"), ProviderUnavailable),
        }
        if kind in on_lookup:
            lookup_response, lookup_error = on_lookup[kind]
            self._lookup(lookup_response)
            return lookup_error
        self._lookup(ck_response("lookup_one"))
        response, error = DOWNLOAD_FAILURES[kind]
        self._download(response)
        return error

    def failure(self, kind: str) -> type[ReferenceProviderError]:
        """Script one failure; return the error type the provider must raise."""

        on_resolve: dict[str, tuple[HttpResponse, type[ReferenceProviderError]]] = {
            "link not found (404)": (ck_response({}, status=404), LinkRevoked),
            "link not found (code)": (ck_response("error_not_found", status=404), LinkRevoked),
            "link needs login": (ck_response("resolve_login_required"), LinkRevoked),
        }
        if kind in on_resolve:
            resolve_response, resolve_error = on_resolve[kind]
            self._resolve(resolve_response)
            return resolve_error
        self._resolve()
        on_changes: dict[str, tuple[HttpResponse | BaseException, type[ReferenceProviderError]]]
        on_changes = {
            "server error (500)": (ck_response({}, status=500), ProviderUnavailable),
            "bad gateway (502)": (HttpResponse(502, {}, b"<html>"), ProviderUnavailable),
            "network error": (TransportError("network error"), ProviderUnavailable),
            "timeout": (TransportError("timeout"), ProviderUnavailable),
            "malformed JSON": (HttpResponse(200, {}, b"{not json"), ProviderUnavailable),
            "throttled (429)": (ck_response("error_throttled", status=429), Throttled),
            "throttled (503 retryAfter)": (
                ck_response("error_try_again_later", status=503),
                Throttled,
            ),
            "album gone (ZONE_NOT_FOUND)": (ck_response("error_zone_not_found"), LinkRevoked),
        }
        response, error = on_changes[kind]
        self._changes(response)
        return error


def _twin(photo: dict[str, Any], guid: str, suffix: str = "") -> dict[str, Any]:
    """A copy of one listing entry under another guid; suffix changes every checksum."""

    twin: dict[str, Any] = copy.deepcopy(photo) | {"photoGuid": guid}
    for derivative in twin["derivatives"].values():
        derivative["checksum"] += suffix
    return twin


class SharedStreamsHarness:
    """Scripts a FakeTransport for SharedStreamsProvider.

    Every changed album is listing_full.json with one photo added, changed or left out.
    Every poll is one full listing, whatever the stored state holds, so each album is
    scripted once (ADR-0013: a streamCtag is never sent).
    """

    incremental = False
    has_credential = False
    listing_path = "/sharedstreams/webstream"
    failures = (
        "server error (500)",
        "bad gateway (502)",
        "network error",
        "timeout",
        "malformed JSON",
        "throttled (429)",
        "throttled (503 Retry-After)",
        "moved twice",
        "moved to an invalid host",
        "album gone (404 at the stored host)",
    )
    fetch_failures = (
        "lookup server error (500)",
        "lookup throttled (429)",
        "lookup timeout",
        "lookup malformed JSON",
        "lookup moved twice",
        "lookup not found (404)",
        "download host not allowed",
        *DOWNLOAD_FAILURES,
    )

    def __init__(self, transport: FakeTransport) -> None:
        self.transport = transport
        self.provider: ReferenceProvider = SharedStreamsProvider(
            "lib-synth", SS_LINK, transport=transport
        )
        self.stored = SS_STORED
        self.stored_ids: tuple[str, ...] = tuple(f"SYNTH-GUID-000{n}" for n in (1, 2, 3))
        self.new_id = "SYNTH-GUID-0010"
        self.updated_id = "SYNTH-GUID-0001"
        self.removed_id = "SYNTH-GUID-0002"
        self.not_in_album_id = "SYNTH-GUID-0004"
        self.fetch_id = "SYNTH-GUID-0001"
        self.fetch_checksum = "synth-sum-aaaa"  # the rendition full() lists for fetch_id
        self.duplicate_ids: tuple[str, ...] = ("SYNTH-GUID-0001", "SYNTH-GUID-0011")
        self.image = ck_jpeg((90, 160, 60))

    def requests(self) -> int:
        return len(self.transport.requests)

    def ready(self) -> None:
        """Nothing to prepare: this provider holds no credential."""

    def _webstream(self, response: Answer) -> None:
        self.transport.add("POST", "/sharedstreams/webstream", response)

    def _photos(self) -> list[dict[str, Any]]:
        photos: list[dict[str, Any]] = ss_fixture("listing_full")["photos"]
        return photos

    def _album(self, photos: list[dict[str, Any]]) -> None:
        """Script listing_full.json with these photos and a new streamCtag, once."""

        body = ss_fixture("listing_full") | {"streamCtag": "SYNTH-CTAG-0002", "photos": photos}
        self._webstream(ss_response(body))

    def empty(self) -> None:
        self._webstream(ss_response("listing_empty"))

    def full(self, resigned: bool = False) -> None:
        # A listing holds no URLs (webasseturls signs them), so a later one reads the same.
        self._webstream(ss_response("listing_full"))

    def added(self) -> None:
        one, two, three = self._photos()
        self._album([one, two, three, _twin(one, self.new_id, "-new")])

    def updated(self) -> None:
        one, two, three = self._photos()
        self._album([_twin(one, self.updated_id, "-v2"), two, three])

    def removed(self) -> None:
        one, _, three = self._photos()
        self._album([one, three])

    def unchanged(self) -> None:
        self.full()  # the same album again: there is no cheaper "unchanged" request

    def duplicates(self) -> None:
        one, two, three = self._photos()
        self._album([one, two, three, _twin(one, self.duplicate_ids[1])])

    def retry_once(self) -> None:
        self._webstream(ss_response("moved", status=330))
        self.full()

    def _asset_urls(self, response: Answer) -> None:
        self.transport.add("POST", "/sharedstreams/webasseturls", response)

    def _download(self, response: Answer) -> None:
        self.transport.add("GET", "/IMG_0001.JPG", response)

    def fetch_ok(self) -> None:
        self._asset_urls(ss_response("asset_urls"))
        self._download(ck_image(self.image))

    def fetch_gone_twice(self) -> None:
        for _ in range(2):
            self._asset_urls(ss_response("asset_urls"))
            self._download(HttpResponse(403, {}, b""))  # an expired signed URL

    def fetch_not_in_album(self) -> None:
        self._asset_urls(ss_response("asset_urls_missing"))

    def fetch_retry_once(self) -> None:
        self._asset_urls(ss_response("moved", status=330))
        self._asset_urls(ss_response("asset_urls"))
        self._download(ck_image(self.image))

    def fetch_failure(self, kind: str) -> type[ReferenceProviderError]:
        """Script one fetch failure; return the error type the provider must raise."""

        moved = ss_response("moved", status=330)
        elsewhere = ss_fixture("asset_urls")
        elsewhere["items"][self.fetch_checksum]["url_location"] = "synthetic.example"
        on_lookup: dict[str, tuple[list[Answer], type[ReferenceProviderError]]] = {
            "lookup server error (500)": ([ss_response({}, status=500)], ProviderUnavailable),
            "lookup throttled (429)": ([ss_response({}, status=429)], Throttled),
            "lookup timeout": ([TransportError("timeout")], ProviderUnavailable),
            "lookup malformed JSON": ([NOT_JSON], ProviderUnavailable),
            "lookup moved twice": ([moved, moved], ProviderUnavailable),
            # A fetch never says the link is revoked; only a listing can.
            "lookup not found (404)": ([ss_response({}, status=404)], ProviderUnavailable),
            # Refused before any download request is made.
            "download host not allowed": ([ss_response(elsewhere)], ProviderUnavailable),
        }
        if kind in on_lookup:
            answers, lookup_error = on_lookup[kind]
            for answer in answers:
                self._asset_urls(answer)
            return lookup_error
        self._asset_urls(ss_response("asset_urls"))
        response, error = DOWNLOAD_FAILURES[kind]
        self._download(response)
        return error

    def failure(self, kind: str) -> type[ReferenceProviderError]:
        """Script one listing failure; return the error type the provider must raise."""

        moved = ss_response("moved", status=330)
        not_found = ss_response({}, status=404)
        nowhere = ss_response({"X-Apple-MMe-Host": "synthetic.example"}, status=330)
        throttled = ss_response({}, status=503, headers={"retry-after": "60"})
        kinds: dict[str, tuple[list[Answer], type[ReferenceProviderError]]] = {
            # One request each, except a move: at most one is followed per listing.
            "server error (500)": ([ss_response({}, status=500)], ProviderUnavailable),
            "bad gateway (502)": ([HttpResponse(502, {}, b"<html>")], ProviderUnavailable),
            "network error": ([TransportError("network error")], ProviderUnavailable),
            "timeout": ([TransportError("timeout")], ProviderUnavailable),
            "throttled (429)": ([ss_response({}, status=429)], Throttled),
            "throttled (503 Retry-After)": ([throttled], Throttled),
            "moved twice": ([moved, moved], ProviderUnavailable),
            "moved to an invalid host": ([nowhere], ProviderUnavailable),
            "malformed JSON": ([NOT_JSON], ProviderUnavailable),
            "album gone (404 at the stored host)": ([not_found], LinkRevoked),
        }
        answers, error = kinds[kind]
        for answer in answers:
            self._webstream(answer)
        return error


Harness = CloudKitHarness | SharedStreamsHarness
HARNESSES: dict[str, type[CloudKitHarness] | type[SharedStreamsHarness]] = {
    "ck": CloudKitHarness,
    "ss": SharedStreamsHarness,
}
# One case per provider and failure kind; the test ID reads "<provider>-<kind>".
FAILURES = [
    pytest.param(name, kind, id=f"{name}-{kind}")
    for name, cls in HARNESSES.items()
    for kind in cls.failures
]
FETCH_FAILURES = [
    pytest.param(name, kind, id=f"{name}-{kind}")
    for name, cls in HARNESSES.items()
    for kind in cls.fetch_failures
]


@pytest.fixture(params=list(HARNESSES))
def harness(request: pytest.FixtureRequest, fake_transport: FakeTransport) -> Harness:
    return HARNESSES[request.param](fake_transport)


def ids(listing: ReferenceListing) -> list[str]:
    return [asset.provider_asset_id for asset in listing.assets]


def assert_new(harness: Harness, listing: ReferenceListing) -> ReferenceAsset:
    """The new ID is listed: alone when incremental, else after every stored ID."""

    if harness.incremental:
        assert ids(listing) == [harness.new_id]
        return listing.assets[0]
    assert listing.complete is True
    assert ids(listing) == [*harness.stored_ids, harness.new_id]
    return listing.assets[-1]


def updated_asset(harness: Harness, listing: ReferenceListing) -> ReferenceAsset:
    """The updated asset: the only one listed when incremental, else found by its ID."""

    if harness.incremental:
        (asset,) = listing.assets
        return asset
    assert listing.complete is True
    assert ids(listing) == list(harness.stored_ids)
    return next(a for a in listing.assets if a.provider_asset_id == harness.updated_id)


def assert_removed(harness: Harness, listing: ReferenceListing) -> None:
    """The ID is in `removed` when incremental; else a complete listing leaves it out."""

    if harness.incremental:
        assert listing.removed == frozenset({harness.removed_id})
        assert listing.complete is False
        return
    assert listing.complete is True
    assert listing.removed == frozenset()
    assert ids(listing) == [i for i in harness.stored_ids if i != harness.removed_id]


def fetch(harness: Harness) -> bytes:
    """Fetch as the app does: with the ID and the checksum a listing stored."""

    return harness.provider.fetch_rendition(
        harness.fetch_id, rendition_checksum=harness.fetch_checksum
    )


def test_empty_library(harness: Harness) -> None:
    harness.empty()

    listing = harness.provider.list_changes(ReferenceState())

    assert listing.complete is True
    assert listing.assets == ()
    assert listing.removed == frozenset()
    if harness.incremental:
        assert listing.state.sync_token
    else:
        assert listing.state.sync_token is None  # nothing is kept that could be sent back


def test_new_asset(harness: Harness) -> None:
    harness.added()

    listing = harness.provider.list_changes(harness.stored)

    new = assert_new(harness, listing)
    assert new.rendition.checksum
    assert listing.state.sync_token != harness.stored.sync_token


def test_metadata_update(harness: Harness) -> None:
    harness.full()
    before = {
        a.provider_asset_id: a for a in harness.provider.list_changes(ReferenceState()).assets
    }
    harness.updated()

    after = updated_asset(harness, harness.provider.list_changes(harness.stored))

    old = before[harness.updated_id]
    assert after.provider_asset_id == harness.updated_id
    assert after.change_tag != old.change_tag
    assert after.rendition.checksum != old.rendition.checksum


def test_asset_removed(harness: Harness) -> None:
    harness.removed()

    listing = harness.provider.list_changes(harness.stored)

    assert_removed(harness, listing)


def test_unchanged_album_removes_nothing(harness: Harness) -> None:
    harness.unchanged()

    listing = harness.provider.list_changes(harness.stored)

    if harness.incremental:
        assert listing.complete is False  # so the caller removes nothing
        assert listing.assets == ()
        assert listing.removed == frozenset()
        assert listing.state.sync_token
        return
    # A complete listing with every stored ID: absence is the only removal, so none happens.
    assert listing.complete is True
    assert listing.removed == frozenset()
    assert ids(listing) == list(harness.stored_ids)
    assert listing.state == replace(harness.stored, sync_token=None)
    assert harness.transport.bodies() == [{"streamCtag": None}]  # one request, no streamCtag


def test_asset_not_in_album_is_absent_from_full_listing(harness: Harness) -> None:
    harness.full()

    listing = harness.provider.list_changes(ReferenceState())

    assert listing.complete is True
    assert harness.not_in_album_id not in ids(listing)
    assert ids(listing) == list(harness.stored_ids)


def test_duplicate_content_gives_one_asset_per_id(harness: Harness) -> None:
    harness.duplicates()

    listing = harness.provider.list_changes(ReferenceState())

    assert len(ids(listing)) == len(set(ids(listing)))
    twins = [a for a in listing.assets if a.provider_asset_id in harness.duplicate_ids]
    assert [a.provider_asset_id for a in twins] == list(harness.duplicate_ids)
    assert len({a.rendition.checksum for a in twins}) <= 1  # same content, one asset each


def test_ids_are_stable_when_urls_are_resigned(harness: Harness) -> None:
    harness.full()
    first = harness.provider.list_changes(ReferenceState())
    harness.full(resigned=True)

    second = harness.provider.list_changes(ReferenceState())

    assert ids(first) == ids(second)
    assert [a.rendition for a in first.assets] == [a.rendition for a in second.assets]


def test_retry_once_when_listing(harness: Harness) -> None:
    harness.retry_once()

    listing = harness.provider.list_changes(harness.stored)

    if harness.has_credential:
        assert listing.complete is False
    else:  # the retry followed a partition move: the new host is kept
        assert listing.complete is True
        assert listing.state.partition_host == SS_MOVED_HOST


@pytest.mark.parametrize(("harness", "kind"), FAILURES, indirect=["harness"])
def test_provider_unavailable(harness: Harness, kind: str) -> None:
    expected = harness.failure(kind)

    with pytest.raises(expected) as caught:
        harness.provider.list_changes(harness.stored)

    assert isinstance(caught.value, ReferenceProviderError)
    if isinstance(caught.value, Throttled):
        assert caught.value.retry_after > 0


def test_fetch_returns_rendition_bytes(harness: Harness) -> None:
    harness.fetch_ok()

    assert fetch(harness) == harness.image


def test_fetch_needs_only_what_a_listing_stored(harness: Harness) -> None:
    harness.full()
    listing = harness.provider.list_changes(ReferenceState())
    listed = next(a for a in listing.assets if a.provider_asset_id == harness.fetch_id)
    before = harness.requests()
    harness.fetch_ok()

    data = harness.provider.fetch_rendition(
        listed.provider_asset_id, rendition_checksum=listed.rendition.checksum
    )

    assert data == harness.image
    assert listed.rendition.checksum == harness.fetch_checksum
    fetch_paths = harness.transport.paths()[before:]
    assert not [path for path in fetch_paths if path.endswith(harness.listing_path)]


def test_download_failure_gone_after_one_fresh_lookup(harness: Harness) -> None:
    harness.ready()
    before = harness.requests()
    harness.fetch_gone_twice()

    with pytest.raises(RenditionGone):
        fetch(harness)

    assert harness.requests() - before == 4  # lookup, gone, lookup, gone: no third try


def test_download_failure_photo_left_the_album(harness: Harness) -> None:
    harness.fetch_not_in_album()

    with pytest.raises(RenditionGone):
        fetch(harness)


def test_retry_once_during_fetch(harness: Harness) -> None:
    harness.fetch_retry_once()

    assert fetch(harness) == harness.image


@pytest.mark.parametrize(("harness", "kind"), FETCH_FAILURES, indirect=["harness"])
def test_fetch_provider_unavailable(harness: Harness, kind: str) -> None:
    expected = harness.fetch_failure(kind)

    with pytest.raises(expected) as caught:
        fetch(harness)

    assert type(caught.value) is expected
    if isinstance(caught.value, Throttled):
        assert caught.value.retry_after > 0
