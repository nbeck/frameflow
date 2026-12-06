"""Reference provider contract: listing and fetch (RM3a/RM3b, issue #141, ADR-0013).

Every ReferenceProvider must meet these rules. Each provider supplies a harness
that scripts its own transport; the assertions are the same for all of them.

- empty library: a complete listing with no assets and no removals;
- new asset: it appears with a stable provider_asset_id and a rendition;
- metadata update: the same ID comes back with the new change tag and rendition;
- asset removed: its ID is in `removed` (incremental), or it is absent (full listing);
- duplicate content: one asset per provider ID, and IDs stay the same across listings
  even when download URLs are re-signed;
- download failure: a rendition gone twice (with one fresh lookup between) raises
  RenditionGone in exactly 4 requests; a photo no longer in the album raises RenditionGone;
- retry: a rejected credential is renewed once and the call succeeds, when listing and
  when fetching;
- provider unavailable: every failure raises a ReferenceProviderError subclass.

All data is synthetic; image bytes are a JPEG built in memory. No network is used.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from conftest import FakeTransport, ck_fixture, ck_image, ck_jpeg, ck_response
from frameflow.providers import (
    CloudKitProvider,
    LinkRevoked,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceProvider,
    ReferenceProviderError,
    ReferenceState,
    RenditionGone,
    Throttled,
)
from frameflow.providers.cloudkit import HttpResponse, TransportError

pytestmark = [pytest.mark.contract, pytest.mark.usefixtures("cloudkit_no_network")]

STORED = ReferenceState(
    zone_name="SharedCollection-00000000-0000-4000-8000-0000000000aa",
    zone_owner="_synthetic_owner",
    partition_host="p00-ckdatabasews.icloud.com",
    sync_token="SYNCTOKENSYNTH-1",  # noqa: S106 - synthetic
)


class CloudKitHarness:
    """Scripts a FakeTransport for CloudKitProvider."""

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

    def credential_rejected_once(self) -> None:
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

    def fetch_credential_rejected_once(self) -> None:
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
        on_download: dict[str, tuple[HttpResponse | BaseException, type[ReferenceProviderError]]]
        on_download = {
            "download server error (500)": (HttpResponse(500, {}, b""), ProviderUnavailable),
            "download network error": (TransportError("network error"), ProviderUnavailable),
            "download timeout": (TransportError("timeout"), ProviderUnavailable),
            "download throttled (429)": (HttpResponse(429, {"retry-after": "60"}, b""), Throttled),
            "download throttled (503 Retry-After)": (
                HttpResponse(503, {"retry-after": "60"}, b""),
                Throttled,
            ),
            "download over the size cap": (
                TransportError("response too large"),
                ProviderUnavailable,
            ),
        }
        response, error = on_download[kind]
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


HARNESSES: dict[str, Callable[[FakeTransport], CloudKitHarness]] = {"ck": CloudKitHarness}

FAILURES = [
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
]

FETCH_FAILURES = [
    "lookup server error (500)",
    "lookup throttled (429)",
    "lookup timeout",
    "download server error (500)",
    "download network error",
    "download timeout",
    "download throttled (429)",
    "download throttled (503 Retry-After)",
    "download over the size cap",
]


@pytest.fixture(params=list(HARNESSES))
def harness(request: pytest.FixtureRequest, fake_transport: FakeTransport) -> Any:
    return HARNESSES[request.param](fake_transport)


def ids(listing: ReferenceListing) -> list[str]:
    return [asset.provider_asset_id for asset in listing.assets]


def test_empty_library(harness: CloudKitHarness) -> None:
    harness.empty()

    listing = harness.provider.list_changes(ReferenceState())

    assert listing.complete is True
    assert listing.assets == ()
    assert listing.removed == frozenset()
    assert listing.state.sync_token


def test_new_asset(harness: CloudKitHarness) -> None:
    harness.added()

    listing = harness.provider.list_changes(harness.stored)

    assert ids(listing) == [harness.new_id]
    assert listing.assets[0].rendition.checksum
    assert listing.state.sync_token != harness.stored.sync_token


def test_metadata_update(harness: CloudKitHarness) -> None:
    harness.full()
    before = {
        a.provider_asset_id: a for a in harness.provider.list_changes(ReferenceState()).assets
    }
    harness.updated()

    (after,) = harness.provider.list_changes(harness.stored).assets

    old = before[harness.updated_id]
    assert after.provider_asset_id == harness.updated_id
    assert after.change_tag != old.change_tag
    assert after.rendition.checksum != old.rendition.checksum


def test_asset_removed_incremental(harness: CloudKitHarness) -> None:
    harness.removed()

    listing = harness.provider.list_changes(harness.stored)

    assert listing.removed == frozenset({harness.removed_id})
    assert listing.complete is False


def test_asset_not_in_album_is_absent_from_full_listing(harness: CloudKitHarness) -> None:
    harness.full()

    listing = harness.provider.list_changes(ReferenceState())

    assert listing.complete is True
    assert harness.not_in_album_id not in ids(listing)


def test_duplicate_content_gives_one_asset_per_id(harness: CloudKitHarness) -> None:
    harness.full()

    listing = harness.provider.list_changes(ReferenceState())

    assert len(ids(listing)) == len(set(ids(listing)))


def test_ids_are_stable_when_urls_are_resigned(harness: CloudKitHarness) -> None:
    harness.full()
    first = harness.provider.list_changes(ReferenceState())
    harness.full(resigned=True)

    second = harness.provider.list_changes(ReferenceState())

    assert ids(first) == ids(second)
    assert [a.rendition for a in first.assets] == [a.rendition for a in second.assets]


def test_retry_after_rejected_credential(harness: CloudKitHarness) -> None:
    harness.credential_rejected_once()

    listing = harness.provider.list_changes(harness.stored)

    assert listing.complete is False


@pytest.mark.parametrize("kind", FAILURES)
def test_provider_unavailable(harness: CloudKitHarness, kind: str) -> None:
    expected = harness.failure(kind)

    with pytest.raises(expected) as caught:
        harness.provider.list_changes(harness.stored)

    assert isinstance(caught.value, ReferenceProviderError)
    if isinstance(caught.value, Throttled):
        assert caught.value.retry_after > 0


def test_fetch_returns_rendition_bytes(harness: CloudKitHarness) -> None:
    harness.fetch_ok()

    assert harness.provider.fetch_rendition(harness.fetch_id) == harness.image


def test_download_failure_gone_after_one_fresh_lookup(harness: CloudKitHarness) -> None:
    harness.ready()
    before = harness.requests()
    harness.fetch_gone_twice()

    with pytest.raises(RenditionGone):
        harness.provider.fetch_rendition(harness.fetch_id)

    assert harness.requests() - before == 4  # lookup, 410, lookup, 410: no third try


def test_download_failure_photo_left_the_album(harness: CloudKitHarness) -> None:
    harness.fetch_not_in_album()

    with pytest.raises(RenditionGone):
        harness.provider.fetch_rendition(harness.fetch_id)


def test_retry_after_rejected_credential_during_fetch(harness: CloudKitHarness) -> None:
    harness.fetch_credential_rejected_once()

    assert harness.provider.fetch_rendition(harness.fetch_id) == harness.image


@pytest.mark.parametrize("kind", FETCH_FAILURES)
def test_fetch_provider_unavailable(harness: CloudKitHarness, kind: str) -> None:
    expected = harness.fetch_failure(kind)

    with pytest.raises(expected) as caught:
        harness.provider.fetch_rendition(harness.fetch_id)

    assert type(caught.value) is expected
    if isinstance(caught.value, Throttled):
        assert caught.value.retry_after > 0
