"""Request-path rendition fetcher and the shared Apple pause (RM6a).

Every provider here is a fake: no network, synthetic tokens and asset IDs only.
"""

import base64
import logging
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from pydantic import SecretStr

import frameflow.api.dependencies as dependencies
from frameflow.config import Settings
from frameflow.domain import Library, LocalSource, Photo, ReferenceSource, reference_photo_id
from frameflow.providers import (
    CloudKitProvider,
    LinkRevoked,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceState,
    RenditionGone,
    SharedStreamsProvider,
    Throttled,
    TokenExpired,
)
from frameflow.security import LinkCipher
from frameflow.services.reference_fetch import (
    MIN_PAUSE_SECONDS,
    ApplePause,
    FetchFailed,
    ReferenceFetcher,
    get_apple_pause,
    reference_provider_factory,
)
from frameflow.storage import LibraryRepository, initialize_database

pytestmark = pytest.mark.unit

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
OTHER_SECRET = "SYNTHLINKTOKENOTHER98765"  # noqa: S105 - synthetic
ASSET = "SYNTHASSET/0001+x"


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@dataclass
class FakeProvider:
    result: bytes | Exception = b"jpeg-bytes"
    release: threading.Event | None = None
    calls: list[str] = field(default_factory=list)
    checksums: list[str | None] = field(default_factory=list)
    provider: str = "ck"

    def list_changes(self, state: ReferenceState) -> ReferenceListing:  # pragma: no cover
        raise AssertionError("the fetcher never lists")

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        self.calls.append(provider_asset_id)
        self.checksums.append(rendition_checksum)
        if self.release is not None:
            self.release.wait(5)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@dataclass
class Factory:
    provider: FakeProvider = field(default_factory=FakeProvider)
    tokens: list[str] = field(default_factory=list)

    def __call__(self, library: Library, token: str) -> FakeProvider:
        self.tokens.append(token)
        return self.provider


@dataclass
class World:
    connection: sqlite3.Connection
    cipher: LinkCipher
    clock: Clock
    pause: ApplePause
    factory: Factory

    def fetcher(self, timeout: float = 5.0) -> ReferenceFetcher:
        return ReferenceFetcher(
            LibraryRepository(self.connection),
            self.cipher,
            self.pause,
            provider_factory=self.factory,
            timeout=timeout,
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    connection = initialize_database(tmp_path / "frameflow.db")
    cipher = LinkCipher(base64.b64decode(KEY_B64))
    LibraryRepository(connection).add_reference(
        Library(
            id="family",
            name="Family",
            provider="ck",
            link_token_enc=cipher.encrypt("family", SECRET),
        ),
        10,
    )
    clock = Clock()
    try:
        yield World(connection, cipher, clock, ApplePause(clock), Factory())
    finally:
        connection.close()


def _photo(library_id: str = "family") -> Photo:
    return Photo(
        id=reference_photo_id("ck", library_id, ASSET),
        library_id=library_id,
        source=ReferenceSource("ck", ASSET),
    )


# --- ApplePause --------------------------------------------------------------------------


def test_pause_is_active_until_its_deadline_then_clears() -> None:
    clock = Clock()
    pause = ApplePause(clock)
    assert not pause.active()

    assert pause.pause_for(60.0) == 1060.0
    clock.t = 1059.0
    assert pause.paused_until() == 1060.0
    clock.t = 1060.0
    assert pause.paused_until() is None
    assert not pause.active()


def test_pause_never_shortens_a_longer_pause() -> None:
    clock = Clock()
    pause = ApplePause(clock)
    pause.pause_for(600.0)

    assert pause.pause_for(60.0) == 1600.0
    assert pause.pause_for(900.0) == 1900.0


def test_get_apple_pause_is_one_shared_object() -> None:
    assert get_apple_pause() is get_apple_pause()


# --- ReferenceFetcher --------------------------------------------------------------------


def test_fetch_returns_the_rendition_bytes(world: World) -> None:
    fetcher = world.fetcher()

    data = fetcher.fetch(fetcher.prepare(_photo()))

    assert data == b"jpeg-bytes"
    assert world.factory.provider.calls == [ASSET]
    assert world.factory.tokens == [SECRET]
    fetcher.close()


def test_fetch_passes_the_stored_rendition_checksum(world: World) -> None:
    fetcher = world.fetcher()
    listed = Photo(
        id=reference_photo_id("ck", "family", ASSET),
        library_id="family",
        source=ReferenceSource("ck", ASSET, rendition_checksum="synth-sum-aaaa"),
    )

    fetcher.fetch(fetcher.prepare(listed))
    fetcher.fetch(fetcher.prepare(_photo()))  # a row with no stored checksum

    assert world.factory.provider.checksums == ["synth-sum-aaaa", None]
    assert "synth-sum-aaaa" not in repr(fetcher.prepare(listed))
    fetcher.close()


def test_provider_is_reused_until_the_library_row_changes(world: World) -> None:
    fetcher = world.fetcher()
    fetcher.prepare(_photo())
    fetcher.prepare(_photo())
    assert world.factory.tokens == [SECRET]

    repository = LibraryRepository(world.connection)
    repository.set_link("family", world.cipher.encrypt("family", OTHER_SECRET))
    world.connection.execute(
        "UPDATE libraries SET updated_at = '2099-01-01 00:00:00' WHERE id = 'family'"
    )
    world.connection.commit()
    fetcher.prepare(_photo())

    assert world.factory.tokens == [SECRET, OTHER_SECRET]


def test_prepare_rejects_a_local_photo(world: World) -> None:
    local = Photo(id="ab" * 32, library_id="default", source=LocalSource(Path("x.jpg")))

    with pytest.raises(ValueError, match="reference photo"):
        world.fetcher().prepare(local)


def test_prepare_fails_for_a_library_without_a_link(world: World) -> None:
    with pytest.raises(FetchFailed) as caught:
        world.fetcher().prepare(_photo("gone"))

    assert caught.value.outcome == "no_link"
    assert caught.value.record
    assert world.factory.tokens == []


def test_prepare_fails_when_the_link_cannot_be_decrypted(world: World) -> None:
    other_cipher = LinkCipher(b"OTHERKEY" * 4)
    fetcher = ReferenceFetcher(
        LibraryRepository(world.connection),
        other_cipher,
        world.pause,
        provider_factory=world.factory,
    )

    with pytest.raises(FetchFailed) as caught:
        fetcher.prepare(_photo())

    assert caught.value.outcome == "link_key"
    assert world.factory.tokens == []


def test_prepare_fails_with_a_fixed_word_when_the_factory_refuses_the_library(
    world: World,
) -> None:
    def refuse(library: Library, token: str) -> FakeProvider:
        raise ValueError(f"unknown reference provider for {token}")

    fetcher = ReferenceFetcher(
        LibraryRepository(world.connection), world.cipher, world.pause, provider_factory=refuse
    )

    with pytest.raises(FetchFailed) as caught:
        fetcher.prepare(_photo())

    error = caught.value
    assert error.outcome == "provider"
    assert error.record
    assert error.__cause__ is None
    assert error.__context__ is None
    assert SECRET not in f"{error} {error!r} {error.args} {vars(error)}"


def test_prepare_and_fetch_make_no_call_while_paused(world: World) -> None:
    fetcher = world.fetcher()
    job = fetcher.prepare(_photo())
    world.pause.pause_for(60.0)

    for call in (lambda: fetcher.prepare(_photo()), lambda: fetcher.fetch(job)):
        with pytest.raises(FetchFailed) as caught:
            call()
        assert caught.value.outcome == "paused"
        assert not caught.value.record
    assert world.factory.provider.calls == []


def test_throttled_sets_the_shared_pause_for_at_least_a_minute(world: World) -> None:
    world.factory.provider.result = Throttled("slow down", retry_after=5.0)
    fetcher = world.fetcher()

    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch(fetcher.prepare(_photo()))

    assert caught.value.outcome == "throttled"
    assert not caught.value.record
    assert world.pause.paused_until() == world.clock.t + MIN_PAUSE_SECONDS
    fetcher.close()


def test_throttled_pause_follows_a_longer_retry_after(world: World) -> None:
    world.factory.provider.result = Throttled("slow down", retry_after=900.0)
    fetcher = world.fetcher()

    with pytest.raises(FetchFailed):
        fetcher.fetch(fetcher.prepare(_photo()))

    assert world.pause.paused_until() == world.clock.t + 900.0
    fetcher.close()


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (LinkRevoked("revoked"), "link_revoked"),
        (ProviderUnavailable("down"), "provider_unavailable"),
        (TokenExpired("expired"), "token_expired"),
        (RenditionGone("gone"), "rendition_gone"),
        (RuntimeError("unexpected"), "error"),
    ],
)
def test_provider_errors_become_fetch_failed(world: World, error: Exception, outcome: str) -> None:
    world.factory.provider.result = error
    fetcher = world.fetcher()

    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch(fetcher.prepare(_photo()))

    assert caught.value.outcome == outcome
    assert caught.value.record
    assert not world.pause.active()
    fetcher.close()


def test_a_slow_fetch_times_out(world: World) -> None:
    release = threading.Event()
    world.factory.provider.release = release
    fetcher = world.fetcher(timeout=0.1)
    try:
        with pytest.raises(FetchFailed) as caught:
            fetcher.fetch(fetcher.prepare(_photo()))
        assert caught.value.outcome == "timeout"
        assert caught.value.record
    finally:
        release.set()
        fetcher.close()


def test_fetcher_logs_hold_no_token_or_asset_id(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.factory.provider.result = Throttled(f"slow down {ASSET}", retry_after=5.0)
    fetcher = world.fetcher()
    caplog.set_level(logging.DEBUG)

    job = fetcher.prepare(_photo())
    with pytest.raises(FetchFailed):
        fetcher.fetch(job)

    assert "library=family" in caplog.text
    for secret in (SECRET, ASSET, _photo().id):
        assert secret not in caplog.text
        assert secret not in repr(job)
    fetcher.close()


# --- Prefetch lane (RM6b) ----------------------------------------------------------------


def test_prefetch_lane_has_its_own_provider_and_lock(world: World) -> None:
    fetcher = world.fetcher()

    serve = fetcher.prepare(_photo())
    prefetch = fetcher.prepare(_photo(), lane="prefetch")

    assert prefetch.entry is not serve.entry
    assert prefetch.entry.lock is not serve.entry.lock
    assert fetcher.prepare(_photo(), lane="prefetch").entry is prefetch.entry  # reused
    assert len(world.factory.tokens) == 2


def test_fetch_inline_runs_on_the_caller_thread_while_the_serve_lane_is_busy(
    world: World,
) -> None:
    fetcher = world.fetcher()
    serve = fetcher.prepare(_photo())
    prefetch = fetcher.prepare(_photo(), lane="prefetch")
    result: list[bytes] = []

    with serve.entry.lock:  # a display's real fetch holds the serve lane
        worker = threading.Thread(target=lambda: result.append(fetcher.fetch_inline(prefetch)))
        worker.start()
        worker.join(5)

    assert result == [b"jpeg-bytes"]
    assert fetcher._executor is None  # the serve pool was never started


def test_fetch_inline_makes_no_call_while_paused(world: World) -> None:
    fetcher = world.fetcher()
    job = fetcher.prepare(_photo(), lane="prefetch")
    world.pause.pause_for(60.0)

    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch_inline(job)

    assert caught.value.outcome == "paused" and caught.value.record is False
    assert world.factory.provider.calls == []


def test_fetch_inline_throttle_sets_the_shared_pause(world: World) -> None:
    world.factory.provider.result = Throttled("slow down", retry_after=900.0)
    fetcher = world.fetcher()

    with pytest.raises(FetchFailed) as caught:
        fetcher.fetch_inline(fetcher.prepare(_photo(), lane="prefetch"))

    assert caught.value.outcome == "throttled" and caught.value.record is False
    assert world.pause.paused_until() == 1900.0


# --- Wiring ------------------------------------------------------------------------------


@pytest.fixture
def clean_fetcher_cache() -> Iterator[None]:
    dependencies.get_reference_fetcher.cache_clear()
    dependencies.get_prefetcher.cache_clear()
    yield
    dependencies.get_reference_fetcher.cache_clear()
    dependencies.get_prefetcher.cache_clear()


@pytest.mark.parametrize(
    ("enabled", "key", "wired"),
    [(False, KEY_B64, False), (True, None, False), (True, "  ", False), (True, KEY_B64, True)],
)
def test_fetcher_is_wired_only_when_reference_sync_is_on_and_a_key_is_set(
    monkeypatch: pytest.MonkeyPatch,
    world: World,
    clean_fetcher_cache: None,
    enabled: bool,
    key: str | None,
    wired: bool,
) -> None:
    settings = Settings(
        reference_sync_enabled=enabled,
        link_key=SecretStr(key) if key is not None else None,
    )
    monkeypatch.setattr(dependencies, "get_settings", lambda: settings)
    monkeypatch.setattr(dependencies, "get_database_connection", lambda: world.connection)

    fetcher = dependencies.get_reference_fetcher()

    assert (fetcher is not None) is wired
    assert (dependencies.get_prefetcher() is not None) is wired  # no fetcher, no prefetch
    if fetcher is not None:
        assert fetcher.pause is get_apple_pause()


# --- provider factory dispatch (issue #157) ----------------------------------------------

SS_TOKEN = "B0SYNTHETICTOKEN_SYNTH"  # noqa: S105 - synthetic; partition characters "0S"
SS_COMPUTED_HOST = "p28-sharedstreams.icloud.com"
SS_STORED_HOST = "p42-sharedstreams.icloud.com"


def _row(provider: str, provider_state: str | None = None) -> Library:
    return Library(
        id="lib-synth", name="Synthetic", provider=provider, provider_state=provider_state
    )


def test_factory_builds_a_cloudkit_provider_for_a_ck_library() -> None:
    provider = reference_provider_factory()(_row("ck"), SECRET)

    assert isinstance(provider, CloudKitProvider)
    assert provider.library_id == "lib-synth"


def test_factory_builds_a_sharedstreams_provider_with_the_stored_host() -> None:
    state = ReferenceState(
        partition_host=SS_STORED_HOST,
        sync_token="SYNTH-CTAG-0001",  # noqa: S106 - synthetic
    ).to_json()

    provider = reference_provider_factory()(_row("ss", state), SS_TOKEN)

    assert isinstance(provider, SharedStreamsProvider)
    assert provider.library_id == "lib-synth"
    assert provider._host == SS_STORED_HOST


@pytest.mark.parametrize(
    "provider_state",
    [
        None,
        "",
        "{}",
        "not json",
        "[]",
        '"text"',
        '{"partition_host": 42}',
        '{"partition_host": "synthetic.example"}',
        '{"partition_host": "p42-sharedstreams.icloud.com.synthetic.example"}',
        '{"partition_host": "p42-sharedstreams.icloud.com/x"}',
    ],
)
def test_factory_falls_back_to_the_computed_host_for_bad_state(provider_state: str | None) -> None:
    provider = reference_provider_factory()(_row("ss", provider_state), SS_TOKEN)

    assert isinstance(provider, SharedStreamsProvider)
    assert provider._host == SS_COMPUTED_HOST


@pytest.mark.parametrize("provider", ["local", "xx", ""])
def test_factory_refuses_an_unknown_provider_with_fixed_text(provider: str) -> None:
    with pytest.raises(ValueError, match=r"^unknown reference provider$") as raised:
        reference_provider_factory()(_row(provider), SECRET)

    assert SECRET not in str(raised.value) + repr(raised.value)


def test_factory_error_for_a_token_that_fits_no_rule_names_no_token() -> None:
    bad = "9NOTALEGACYTOKENSYNTH"

    with pytest.raises(ValueError) as raised:
        reference_provider_factory()(_row("ss"), bad)

    assert bad not in str(raised.value) + repr(raised.value)
