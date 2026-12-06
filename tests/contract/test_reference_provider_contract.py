"""Reference provider contract: listing (RM3a, issue #141, ADR-0013).

Every ReferenceProvider must meet these listing rules. Each provider supplies a harness
that scripts its own transport; the assertions are the same for all of them.

- empty library: a complete listing with no assets and no removals;
- new asset: it appears with a stable provider_asset_id and a rendition;
- metadata update: the same ID comes back with the new change tag and rendition;
- asset removed: its ID is in `removed` (incremental), or it is absent (full listing);
- duplicate content: one asset per provider ID, and IDs stay the same across listings
  even when download URLs are re-signed;
- retry: a rejected credential is renewed once and the call succeeds;
- provider unavailable: every failure raises a ReferenceProviderError subclass.

Download failure is RM3b (fetch_rendition). All data is synthetic; no network is used.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from conftest import FakeTransport, ck_fixture, ck_response
from frameflow.providers import (
    CloudKitProvider,
    LinkRevoked,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceProvider,
    ReferenceProviderError,
    ReferenceState,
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
        self._resolved = False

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
