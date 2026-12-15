"""Sliding-hour Apple request budgets (RM7a): window, scopes, provider hook, settings.

Synthetic IDs and tokens only; no network.
"""

import base64
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

import frameflow.api.dependencies as dependencies
from conftest import FakeTransport, ck_image, ck_jpeg, ck_response, ss_response
from frameflow.config import ConfigurationError, Settings, validate_settings
from frameflow.domain import Library, Photo, ReferenceSource, reference_photo_id
from frameflow.providers import (
    CloudKitProvider,
    ReferenceListing,
    ReferenceState,
    SharedStreamsProvider,
)
from frameflow.security import LinkCipher
from frameflow.services.reference_fetch import (
    ApplePause,
    FetchFailed,
    ReferenceFetcher,
    reference_provider_factory,
)
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository, initialize_database

pytestmark = pytest.mark.unit

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
ASSET = "SYNTHASSET/0001+x"
CK_TOKEN = "LINKTOKENSYNTH-0123456789abcdef"  # noqa: S105 - synthetic
SS_TOKEN = "B0SYNTHETICTOKEN_SYNTH"  # noqa: S105 - synthetic


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def budget(clock: Clock, per_library: int = 3, global_limit: int = 5) -> RequestBudget:
    return RequestBudget(per_library, global_limit, monotonic=clock)


def _library(provider: str) -> Library:
    return Library(id="lib-synth", name="Synthetic", provider=provider)


# --- window and scopes -------------------------------------------------------------------


def test_budget_allows_until_the_library_limit() -> None:
    clock = Clock()
    b = budget(clock)
    for _ in range(2):
        b.record("a")
    assert b.allows("a") and b.exhausted("a") is None

    b.record("a")

    assert not b.allows("a")
    assert b.exhausted("a") == "library"


def test_library_limit_blocks_only_that_library() -> None:
    b = budget(Clock())
    for _ in range(3):
        b.record("a")

    assert b.exhausted("a") == "library"
    assert b.exhausted("b") is None


def test_global_limit_blocks_every_library() -> None:
    b = budget(Clock(), per_library=10, global_limit=4)
    for library in ("a", "a", "b", "b"):
        b.record(library)

    assert b.exhausted("a") == "global"
    assert b.exhausted("b") == "global"
    assert b.exhausted("c") == "global"


def test_library_scope_is_reported_first_when_both_are_spent() -> None:
    b = budget(Clock(), per_library=2, global_limit=2)
    b.record("a")
    b.record("a")

    assert b.exhausted("a") == "library"


def test_requests_leave_the_window_after_an_hour() -> None:
    clock = Clock()
    b = budget(clock)
    for _ in range(3):
        b.record("a")
    assert not b.allows("a")

    clock.t += 3599.0
    assert not b.allows("a")
    clock.t += 1.0

    assert b.allows("a")
    assert b.usage("a").library_used == 0
    assert b.usage("a").global_used == 0


def test_window_slides_rather_than_resetting() -> None:
    clock = Clock()
    b = budget(clock)
    b.record("a")
    clock.t += 1800.0
    b.record("a")
    b.record("a")
    assert not b.allows("a")

    clock.t += 1800.0  # the first request is now an hour old; the other two are not

    assert b.allows("a")
    assert b.usage("a").library_used == 2


def test_wait_seconds_is_the_time_until_the_budget_frees() -> None:
    clock = Clock()
    b = budget(clock)
    assert b.wait_seconds("a") == 0.0
    b.record("a")
    clock.t += 100.0
    b.record("a")
    clock.t += 100.0
    b.record("a")

    # Spent at the limit: the oldest request leaves 3600 s after it was made.
    assert b.wait_seconds("a") == pytest.approx(3600.0 - 200.0)


def test_wait_seconds_counts_an_overshoot() -> None:
    clock = Clock()
    b = budget(clock, per_library=2, global_limit=100)
    b.record("a")
    clock.t += 10.0
    b.record("a")
    clock.t += 10.0
    b.record("a")  # one operation overshot the limit by one

    # Two must leave to get under the limit: the request made at +10 s governs, 10 s ago.
    assert b.wait_seconds("a") == pytest.approx(3600.0 - 10.0)


def test_wait_seconds_uses_the_larger_of_library_and_global() -> None:
    clock = Clock()
    b = budget(clock, per_library=2, global_limit=3)
    b.record("b")  # oldest, global only
    clock.t += 50.0
    b.record("a")
    clock.t += 50.0
    b.record("a")

    assert b.exhausted("a") == "library"
    # Library: its oldest (made 50 s ago) frees it in 3550 s. Global: 3500 s. The larger wins.
    assert b.wait_seconds("a") == pytest.approx(3550.0)


def test_usage_reports_counts_and_limits() -> None:
    b = budget(Clock(), per_library=7, global_limit=9)
    b.record("a")
    b.record("b")
    b.record("b")

    usage = b.usage("b")

    assert (usage.library_used, usage.library_limit) == (2, 7)
    assert (usage.global_used, usage.global_limit) == (3, 9)


@pytest.mark.parametrize(("per_library", "global_limit"), [(0, 5), (5, 0), (-1, 5)])
def test_limits_below_one_are_rejected(per_library: int, global_limit: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        RequestBudget(per_library, global_limit)


def test_a_new_budget_starts_empty_after_a_restart() -> None:
    clock = Clock()
    first = budget(clock)
    for _ in range(3):
        first.record("a")
    assert not first.allows("a")

    assert budget(clock).allows("a")  # in memory only: a restart forgives (documented)


# --- provider hook -----------------------------------------------------------------------


def test_provider_counts_each_api_call_and_download(fake_transport: FakeTransport) -> None:
    b = RequestBudget(100, 100)
    fake_transport.add("POST", "/public/records/resolve", ck_response("resolve_ok"))
    fake_transport.add("POST", "/shared/records/lookup", ck_response("lookup_one"))
    fake_transport.add("GET", "/photo.jpg", ck_image(ck_jpeg((200, 30, 30))))
    provider = CloudKitProvider(
        "lib-synth",
        "LINKTOKENSYNTH-0123456789abcdef",
        transport=fake_transport,
        download_transport=fake_transport,
        on_request=lambda: b.record("lib-synth"),
    )

    provider.fetch_rendition("SynthMaster0001+AAAAAAAA/AAA")

    assert b.usage("lib-synth").library_used == 3  # resolve + lookup + download
    assert b.usage("other").library_used == 0


def test_provider_counts_listing_requests(fake_transport: FakeTransport) -> None:
    b = RequestBudget(100, 100)
    fake_transport.add("POST", "/public/records/resolve", ck_response("resolve_ok"))
    fake_transport.add("POST", "/shared/changes/zone", ck_response("changes_full_page1"))
    fake_transport.add("POST", "/shared/changes/zone", ck_response("changes_full_page2"))
    provider = CloudKitProvider(
        "lib-synth",
        "LINKTOKENSYNTH-0123456789abcdef",
        transport=fake_transport,
        on_request=lambda: b.record("lib-synth"),
    )

    provider.list_changes(ReferenceState())

    assert b.usage("lib-synth").library_used == 3  # resolve + two pages


def test_ss_provider_counts_each_api_call_and_download(fake_transport: FakeTransport) -> None:
    b = RequestBudget(100, 100)
    fake_transport.add("POST", "/sharedstreams/webstream", ss_response("moved", status=330))
    fake_transport.add("POST", "/sharedstreams/webstream", ss_response("listing_full"))
    fake_transport.add("POST", "/sharedstreams/webasseturls", ss_response("asset_urls"))
    fake_transport.add("GET", "/IMG_0001.JPG", ck_image(ck_jpeg((200, 30, 30))))
    provider = SharedStreamsProvider(
        "lib-synth", SS_TOKEN, transport=fake_transport, on_request=lambda: b.record("lib-synth")
    )

    provider.list_changes(ReferenceState())
    assert b.usage("lib-synth").library_used == 2  # the moved answer + the listing

    provider.fetch_rendition("SYNTH-GUID-0001", rendition_checksum="synth-sum-aaaa")

    assert b.usage("lib-synth").library_used == 4  # + URL lookup + download
    assert b.usage("other").library_used == 0


def test_default_factory_counts_for_its_library() -> None:
    b = RequestBudget(100, 100)
    provider = reference_provider_factory(b)(_library("ck"), CK_TOKEN)

    assert isinstance(provider, CloudKitProvider)
    assert provider._on_request is not None
    provider._on_request()
    assert b.usage("lib-synth").library_used == 1


def test_default_factory_counts_for_an_ss_library() -> None:
    b = RequestBudget(100, 100)
    provider = reference_provider_factory(b)(_library("ss"), SS_TOKEN)

    assert isinstance(provider, SharedStreamsProvider)
    assert provider._on_request is not None
    provider._on_request()
    assert b.usage("lib-synth").library_used == 1
    assert b.usage("other").library_used == 0


@pytest.mark.parametrize(("provider", "token"), [("ck", CK_TOKEN), ("ss", SS_TOKEN)])
def test_default_factory_without_a_budget_counts_nothing(provider: str, token: str) -> None:
    built = reference_provider_factory()(_library(provider), token)

    assert built.provider == provider
    assert built._on_request is None  # type: ignore[attr-defined]


# --- fetcher -----------------------------------------------------------------------------


class FakeProvider:
    provider = "ck"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def list_changes(self, state: ReferenceState) -> ReferenceListing:  # pragma: no cover
        raise AssertionError("the fetcher never lists")

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        self.calls.append(provider_asset_id)
        return b"jpeg-bytes"


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = initialize_database(tmp_path / "frameflow.db")
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    for slug in ("family", "friends"):
        LibraryRepository(conn).add_reference(
            Library(id=slug, name=slug, provider="ck", link_token_enc=cipher.encrypt(slug, SECRET)),
            10,
        )
    yield conn
    conn.close()


def _fetcher(
    connection: sqlite3.Connection, b: RequestBudget, provider: FakeProvider
) -> ReferenceFetcher:
    return ReferenceFetcher(
        LibraryRepository(connection),
        LinkCipher(base64.b64decode(KEY_B64)),
        ApplePause(Clock()),
        provider_factory=lambda library, token: provider,
        budget=b,
    )


def _photo(library_id: str = "family") -> Photo:
    return Photo(
        id=reference_photo_id("ck", library_id, ASSET),
        library_id=library_id,
        source=ReferenceSource("ck", ASSET),
    )


def test_fetcher_is_blocked_only_for_the_spent_library(connection: sqlite3.Connection) -> None:
    b = budget(Clock())
    fetcher = _fetcher(connection, b, FakeProvider())
    for _ in range(3):
        b.record("family")

    assert fetcher.blocked("family")
    assert not fetcher.blocked("friends")


def test_fetcher_is_blocked_by_a_pause_or_no_budget(connection: sqlite3.Connection) -> None:
    fetcher = _fetcher(connection, budget(Clock()), FakeProvider())
    assert not fetcher.blocked("family")

    fetcher.pause.pause_for(60.0)

    assert fetcher.blocked("family")


def test_spent_budget_stops_prepare_without_recording_a_failure(
    connection: sqlite3.Connection,
) -> None:
    b = budget(Clock())
    provider = FakeProvider()
    fetcher = _fetcher(connection, b, provider)
    for _ in range(3):
        b.record("family")

    with pytest.raises(FetchFailed) as excinfo:
        fetcher.prepare(_photo())

    assert excinfo.value.outcome == "budget"
    assert excinfo.value.record is False  # a budget is not the photo's fault
    assert provider.calls == []


def test_spent_budget_stops_fetch_and_fetch_inline(connection: sqlite3.Connection) -> None:
    b = budget(Clock())
    provider = FakeProvider()
    fetcher = _fetcher(connection, b, provider)
    job = fetcher.prepare(_photo())
    assert fetcher.fetch_inline(job) == b"jpeg-bytes"
    provider.calls.clear()
    for _ in range(3):
        b.record("family")

    for call in (fetcher.fetch, fetcher.fetch_inline):
        with pytest.raises(FetchFailed) as excinfo:
            call(job)
        assert (excinfo.value.outcome, excinfo.value.record) == ("budget", False)
    assert provider.calls == []
    fetcher.close()


def test_other_library_still_fetches_while_one_is_spent(connection: sqlite3.Connection) -> None:
    b = budget(Clock())
    provider = FakeProvider()
    fetcher = _fetcher(connection, b, provider)
    for _ in range(3):
        b.record("family")

    job = fetcher.prepare(_photo("friends"))

    assert fetcher.fetch_inline(job) == b"jpeg-bytes"
    fetcher.close()


# --- settings and wiring -----------------------------------------------------------------


def test_budget_defaults_match_the_issue() -> None:
    settings = Settings(photo_library="/fake/photos")

    assert settings.apple_budget_per_library_per_hour == 120
    assert settings.apple_budget_per_hour == 600


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR", "0"),
        ("FRAMEFLOW_APPLE_BUDGET_PER_HOUR", "-5"),
    ],
)
def test_budget_below_one_names_only_the_setting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str, value: str
) -> None:
    monkeypatch.setenv(env, value)
    settings = Settings(photo_library=str(tmp_path))

    with pytest.raises(ConfigurationError, match=f"{env} must be at least 1") as excinfo:
        validate_settings(settings)

    assert value not in str(excinfo.value).replace("at least 1", "")


def test_budget_of_one_is_accepted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FRAMEFLOW_APPLE_BUDGET_PER_LIBRARY_PER_HOUR", "1")
    monkeypatch.setenv("FRAMEFLOW_APPLE_BUDGET_PER_HOUR", "1")

    validate_settings(Settings(photo_library=str(tmp_path)))


def test_get_request_budget_uses_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        photo_library="/fake/photos",
        apple_budget_per_library_per_hour=7,
        apple_budget_per_hour=11,
    )
    monkeypatch.setattr(dependencies, "get_settings", lambda: settings)
    dependencies.get_request_budget.cache_clear()
    try:
        b = dependencies.get_request_budget()
        usage = b.usage("x")
        assert (usage.library_limit, usage.global_limit) == (7, 11)
        assert dependencies.get_request_budget() is b
    finally:
        dependencies.get_request_budget.cache_clear()
