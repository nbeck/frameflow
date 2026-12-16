"""Serving reference photos through the display cache (RM6a, ADR-0014).

A display request for a reference photo with no cached JPEG fetches one rendition from the
provider with the rotation lock released. Every provider here is a fake: no Apple call,
synthetic tokens and asset IDs only.
"""

import base64
import io
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import DisplayEvent, Library, LocalSource, Photo, reference_photo_id
from frameflow.history import RotationHistoryRepository
from frameflow.providers import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceListing,
    ReferenceState,
    RenditionGone,
    Throttled,
    TokenExpired,
)
from frameflow.rotation import RotationEngine
from frameflow.security import LinkCipher
from frameflow.services import PhotoService
from frameflow.services.display_repeat import DisplayRepeatWindow
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.services.prefetch import Prefetcher
from frameflow.services.reference_fetch import ApplePause, FetchJob, ReferenceFetcher
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository, PhotoRepository, initialize_database
from frameflow.workers import ReferenceSyncState, ReferenceSyncWorker

pytestmark = pytest.mark.integration

KEY_B64 = "S0VZU1lOVEhLRVlTWU5USEtFWVNZTlRIS0VZU1lOVEg="  # base64 of b"KEYSYNTH" * 4
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
GPS_IFD = 0x8825


def _rendition(color: tuple[int, int, int] = (10, 200, 90)) -> bytes:
    """A synthetic 2400x1600 JPEG with camera and GPS EXIF tags."""

    exif = Image.Exif()
    exif[0x010F] = "SynthCam"
    gps = exif.get_ifd(GPS_IFD)
    gps[1] = "N"
    gps[2] = (41.0, 52.0, 30.0)
    buffer = io.BytesIO()
    Image.new("RGB", (2400, 1600), color).save(buffer, format="JPEG", exif=exif.tobytes())
    return buffer.getvalue()


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@dataclass
class FakeProvider:
    """Answers fetch_rendition from a per-asset script; records every call."""

    results: dict[str, bytes | Exception] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    started: threading.Event = field(default_factory=threading.Event)
    release: threading.Event | None = None
    hold: str | None = None  # when set, only this asset waits for release
    listing_error: Exception | None = None
    listings: int = 0
    provider: str = "ck"

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        self.listings += 1
        if self.listing_error is not None:
            raise self.listing_error
        raise AssertionError("no listing scripted")

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:
        self.calls.append(provider_asset_id)
        self.started.set()
        if self.release is not None and self.hold in (None, provider_asset_id):
            self.release.wait(5)
        result = self.results.get(provider_asset_id, _rendition())
        if isinstance(result, Exception):
            raise result
        return result


@dataclass
class World:
    db_path: Path
    connection: sqlite3.Connection
    cipher: LinkCipher
    cache: DisplayImageCache
    failures: DisplayFailures
    clock: Clock
    pause: ApplePause
    provider: FakeProvider
    fetchers: list[ReferenceFetcher] = field(default_factory=list)

    def add_photo(self, asset_id: str, *, cached: bool = False) -> Photo:
        photo_id = reference_photo_id("ck", "family", asset_id)
        self.connection.execute(
            "INSERT INTO photos (library_id, source_path, file_size, width, height,"
            " image_format, modified_at, content_hash, available, provider_asset_id)"
            " VALUES ('family', NULL, 0, 0, 0, '', '', ?, 1, ?)",
            (photo_id, asset_id),
        )
        self.connection.commit()
        photo = PhotoRepository(self.connection).get_by_id("family", photo_id)
        assert photo is not None
        if cached:
            self.cache.store(photo, self.cache.render_bytes(_rendition((200, 10, 10))))
        return photo

    def fetcher(self, timeout: float = 5.0) -> ReferenceFetcher:
        fetcher = ReferenceFetcher(
            LibraryRepository(self.connection),
            self.cipher,
            self.pause,
            provider_factory=lambda library, token: self.provider,
            timeout=timeout,
        )
        self.fetchers.append(fetcher)
        return fetcher

    def service(
        self, fetcher: ReferenceFetcher | None = None, prefetcher: Prefetcher | None = None
    ) -> PhotoService:
        return PhotoService(
            photo_repository=PhotoRepository(self.connection),
            history_repository=RotationHistoryRepository(self.connection),
            selection_service=PhotoSelectionService(RotationEngine()),
            display_images=self.cache,
            display_failures=self.failures,
            reference_fetcher=fetcher if fetcher is not None else self.fetcher(),
            prefetcher=prefetcher,
        )

    def history(self, client_id: str) -> list[str]:
        events = RotationHistoryRepository(self.connection).recent_for_client("family", client_id)
        return [event.photo_id for event in events]

    def shown(self, client_id: str, photo: Photo) -> None:
        RotationHistoryRepository(self.connection).record(
            "family", DisplayEvent(photo.id, client_id, datetime.now(UTC))
        )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    db_path = tmp_path / "frameflow.db"
    connection = initialize_database(db_path)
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
    world = World(
        db_path,
        connection,
        cipher,
        DisplayImageCache(tmp_path / "generated", 1920),
        DisplayFailures(),
        clock,
        ApplePause(clock),
        FakeProvider(),
    )
    try:
        yield world
    finally:
        if world.provider.release is not None:
            world.provider.release.set()
        for fetcher in world.fetchers:
            fetcher.close()
        connection.close()


def _ordered(world: World, *asset_ids: str) -> list[str]:
    """The asset IDs sorted the way an empty history picks them (by Photo.id)."""

    return sorted(asset_ids, key=lambda asset: reference_photo_id("ck", "family", asset))


def test_cache_hit_makes_no_provider_call(world: World) -> None:
    photo = world.add_photo("asset-1", cached=True)

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None
    assert served.photo.id == photo.id
    assert served.path == world.cache.path_for(photo)
    assert world.provider.calls == []
    assert world.history("kitchen") == [photo.id]


def test_miss_fetches_once_renders_stores_and_serves_without_exif(world: World) -> None:
    photo = world.add_photo("asset-1")
    service = world.service()

    served = service.get_next_display_image("family", "kitchen")

    assert served is not None
    assert served.photo.id == photo.id
    assert served.path == world.cache.cached(photo)
    with Image.open(served.path) as image:
        assert image.size == (1920, 1280)
        assert not image.getexif()
        assert "exif" not in image.info
    assert world.provider.calls == ["asset-1"]
    assert world.history("kitchen") == [photo.id]

    again = service.get_next_display_image("family", "kitchen")
    assert again is not None and again.photo.id == photo.id
    assert world.provider.calls == ["asset-1"]  # the second request was a cache hit


def test_rotation_lock_is_not_held_during_a_fetch(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    uncached = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.shown("hall", uncached)  # the hall display has seen the uncached one already
    world.provider.release = threading.Event()
    service = world.service()
    results: dict[str, object] = {}

    kitchen = threading.Thread(
        target=lambda: results.update(kitchen=service.get_next_display_image("family", "kitchen"))
    )
    kitchen.start()
    assert world.provider.started.wait(5), "the kitchen fetch never started"

    hall = service.get_next_display_image("family", "hall")  # must not wait for the fetch

    assert hall is not None and hall.photo.id == cached.id
    assert kitchen.is_alive()
    world.provider.release.set()
    kitchen.join(5)
    served = results["kitchen"]
    assert served is not None and served.photo.id == uncached.id  # type: ignore[attr-defined]


def test_two_concurrent_misses_of_one_photo_leave_one_valid_file(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = world.add_photo("asset-1")
    world.provider.release = threading.Event()
    fetcher = world.fetcher()
    service = world.service(fetcher)
    entered = threading.Semaphore(0)
    real_fetch = fetcher.fetch

    def spy(job: FetchJob) -> bytes:
        entered.release()
        return real_fetch(job)

    monkeypatch.setattr(fetcher, "fetch", spy)
    results: list[object] = []
    threads = [
        threading.Thread(
            target=lambda client=client: results.append(
                service.get_next_display_image("family", client)
            )
        )
        for client in ("kitchen", "hall")
    ]
    for thread in threads:
        thread.start()
    assert entered.acquire(timeout=5) and entered.acquire(timeout=5), "both should miss"
    world.provider.release.set()
    for thread in threads:
        thread.join(5)

    assert [served.photo.id for served in results] == [photo.id, photo.id]  # type: ignore[attr-defined]
    assert world.provider.calls == ["asset-1", "asset-1"]
    target = world.cache.path_for(photo)
    assert list(target.parent.iterdir()) == [target]  # no temporary file left
    with Image.open(target) as image:
        image.verify()


@pytest.mark.parametrize(
    "error",
    [LinkRevoked("x"), ProviderUnavailable("x"), TokenExpired("x"), RenditionGone("x")],
)
def test_fetch_error_records_a_failure_and_serves_a_cached_photo(
    world: World, error: Exception
) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    failing = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.provider.results[first] = error

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.failures.contains(failing.id)
    assert [f.error for f in world.failures.snapshot()] == [
        f"FetchFailed:{type(error).__name__[0].lower()}"
        + "".join(f"_{c.lower()}" if c.isupper() else c for c in type(error).__name__[1:])
    ]
    assert world.history("kitchen") == [cached.id]


def test_timeout_records_a_failure_and_serves_a_cached_photo(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    slow = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.provider.release = threading.Event()

    served = world.service(world.fetcher(timeout=0.1)).get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.failures.contains(slow.id)
    assert [f.error for f in world.failures.snapshot()] == ["FetchFailed:timeout"]


def test_after_one_failed_fetch_only_cached_photos_are_tried(world: World) -> None:
    first, second, third = _ordered(world, "asset-a", "asset-b", "asset-c")
    world.add_photo(first)
    world.add_photo(second)
    world.add_photo(third)
    world.provider.results = {asset: ProviderUnavailable("down") for asset in (first, second)}

    assert world.service().get_next_display_image("family", "kitchen") is None
    assert world.provider.calls == [first]  # one fetch per request, then cached only


def test_undecodable_rendition_is_a_failure(world: World) -> None:
    photo = world.add_photo("asset-1")
    world.provider.results["asset-1"] = b"not an image"

    assert world.service().get_next_display_image("family", "kitchen") is None
    assert [f.error for f in world.failures.snapshot()] == ["FetchFailed:render_error"]
    assert world.cache.cached(photo) is None


def test_pause_serves_cached_photos_without_calling_the_provider(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    uncached = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.pause.pause_for(600.0)

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.provider.calls == []
    assert not world.failures.contains(uncached.id)  # a pause is not the photo's fault


def test_pause_with_an_empty_cache_serves_nothing(world: World) -> None:
    world.add_photo("asset-1")
    world.pause.pause_for(600.0)

    assert world.service().get_next_display_image("family", "kitchen") is None
    assert world.provider.calls == []
    assert world.failures.snapshot() == []


def test_request_throttle_pauses_the_sync_worker(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    throttled = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.provider.results[first] = Throttled("slow down", retry_after=3600.0)

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert not world.failures.contains(throttled.id)
    assert world.pause.paused_until() == world.clock.t + 3600.0

    worker = ReferenceSyncWorker(
        world.db_path,
        world.cipher,
        world.cache,
        3600.0,
        ReferenceSyncState(),
        provider_factory=lambda library, token: world.provider,
        pause=world.pause,
        monotonic=world.clock,
    )
    worker.tick(world.connection)
    world.clock.t += 700.0  # past the first poll's due time (at most 60 s + 600 s)
    worker.tick(world.connection)
    assert world.provider.listings == 0  # paused: the worker made no Apple call

    world.clock.t += 3600.0
    world.provider.listing_error = ProviderUnavailable("down")
    worker.tick(world.connection)
    assert world.provider.listings == 1  # the pause ended


def test_worker_throttle_pauses_request_fetches(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    world.provider.listing_error = Throttled("slow down", retry_after=900.0)
    worker = ReferenceSyncWorker(
        world.db_path,
        world.cipher,
        world.cache,
        3600.0,
        ReferenceSyncState(),
        provider_factory=lambda library, token: world.provider,
        pause=world.pause,
        monotonic=world.clock,
    )
    worker.tick(world.connection)
    world.clock.t += 700.0
    worker.tick(world.connection)
    assert world.provider.listings == 1
    assert world.pause.active()

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.provider.calls == []


def test_without_a_fetcher_a_reference_miss_fails_as_before(world: World) -> None:
    photo = world.add_photo("asset-1")
    service = PhotoService(
        photo_repository=PhotoRepository(world.connection),
        history_repository=RotationHistoryRepository(world.connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=world.cache,
        display_failures=world.failures,
    )

    assert service.get_next_display_image("family", "kitchen") is None
    assert world.failures.contains(photo.id)
    assert world.provider.calls == []


def test_original_file_requests_never_fetch(world: World) -> None:
    world.add_photo("asset-1")

    assert world.service().get_next_photo("family", "kitchen") is None
    assert world.provider.calls == []


def test_serving_logs_hold_no_token_asset_or_photo_id(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    ok = world.add_photo(first)
    failing = world.add_photo(second)
    world.provider.results[second] = ProviderUnavailable("down")
    service = world.service()
    caplog.set_level(logging.DEBUG)

    service.get_next_display_image("family", "kitchen")
    service.get_next_display_image("family", "kitchen")

    lines = [r.getMessage() for r in caplog.records if "display fetch" in r.getMessage()]
    assert len(lines) == 2
    assert "outcome=ok" in lines[0] and "fetch_ms=" in lines[0] and "render_ms=" in lines[0]
    assert "outcome=provider_unavailable" in lines[1]
    for secret in (SECRET, first, second, ok.id, failing.id):
        assert secret not in caplog.text


def test_link_that_cannot_be_decrypted_fails_without_a_provider_call(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    broken = world.add_photo(first)
    cached = world.add_photo(second, cached=True)
    fetcher = ReferenceFetcher(
        LibraryRepository(world.connection),
        LinkCipher(b"OTHERKEY" * 4),
        world.pause,
        provider_factory=lambda library, token: world.provider,
    )
    world.fetchers.append(fetcher)

    served = world.service(fetcher).get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.failures.contains(broken.id)
    assert [f.error for f in world.failures.snapshot()] == ["FetchFailed:link_key"]
    assert world.provider.calls == []


# --- Cache cap (RM6b) --------------------------------------------------------------------


def _age(path: Path, seconds: float) -> None:
    when = time.time() - seconds
    os.utime(path, (when, when))


def test_cache_hit_marks_the_file_as_just_served(world: World) -> None:
    photo = world.add_photo("asset-1", cached=True)
    path = world.cache.path_for(photo)
    _age(path, 3600)

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.path == path
    assert path.stat().st_mtime > time.time() - 60


def test_hit_evicted_before_the_touch_is_fetched_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = world.add_photo("asset-1", cached=True)
    path = world.cache.path_for(photo)
    real_touch = world.cache.touch
    touched: list[bool] = []

    def evicted_first(target: Path) -> bool:
        if not touched:
            target.unlink()  # another request's eviction wins the race
        touched.append(real_touch(target))
        return touched[-1]

    monkeypatch.setattr(world.cache, "touch", evicted_first)

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == photo.id
    assert world.provider.calls == ["asset-1"]
    assert path.is_file()
    assert touched == [False]  # the refetched file is served without a second touch
    assert world.history("kitchen") == [photo.id]


def test_store_over_the_cap_evicts_the_least_recently_served_file(
    world: World, tmp_path: Path
) -> None:
    world.cache = DisplayImageCache(tmp_path / "generated", 1920, reference_cap_bytes=1)
    stale = world.add_photo("asset-old", cached=True)
    recent = world.add_photo("asset-recent", cached=True)
    world.shown("kitchen", stale)
    world.shown("kitchen", recent)
    _age(world.cache.path_for(stale), 7200)
    _age(world.cache.path_for(recent), 30)  # inside the grace period
    fresh = world.add_photo("asset-new")

    served = world.service().get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == fresh.id
    assert served.path.is_file()
    assert not world.cache.path_for(stale).exists()
    assert world.cache.path_for(recent).exists()


# --- Prefetch (RM6b) ---------------------------------------------------------------------


class InlineExecutor(Executor):
    """Runs each prefetch at once, so it has finished when the request returns."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        future: Future[Any] = Future()
        future.set_result(fn(*args, **kwargs))
        return future


class SpyPrefetcher(Prefetcher):
    def __init__(self) -> None:
        super().__init__(InlineExecutor())
        self.displays: list[str] = []

    def submit(self, display_id: str, work: Callable[[], None]) -> bool:
        self.displays.append(display_id)
        return super().submit(display_id, work)


def _served_then_next(world: World) -> tuple[Photo, Photo]:
    """A cached photo the display sees first and an uncached one it would see next."""

    first, second = _ordered(world, "asset-a", "asset-b")
    return world.add_photo(first, cached=True), world.add_photo(second)


def test_prefetch_caches_the_next_pick_without_writing_history(world: World) -> None:
    shown, upcoming = _served_then_next(world)
    service = world.service(prefetcher=SpyPrefetcher())

    served = service.get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == shown.id
    assert world.provider.calls == [upcoming.source.provider_asset_id]  # type: ignore[union-attr]
    assert world.cache.cached(upcoming) is not None
    assert world.history("kitchen") == [shown.id]

    following = service.get_next_display_image("family", "kitchen")

    assert following is not None and following.photo.id == upcoming.id
    assert len(world.provider.calls) == 1  # served from the cache
    assert world.failures.snapshot() == []


def test_prefetch_predicts_the_serve_past_100_history_rows(world: World) -> None:
    # #163: with more than 100 history rows, the prediction and the serve must both see the
    # whole history. 101 photos already shown, one cached photo and one uncached photo never
    # shown: the display serves the cached one, then prefetches the uncached one.
    assets = _ordered(world, *(f"asset-{n:03d}" for n in range(103)))
    shown = [world.add_photo(asset) for asset in assets[:101]]
    for photo in shown:
        world.shown("kitchen", photo)
    cached = world.add_photo(assets[101], cached=True)
    upcoming = world.add_photo(assets[102])
    service = world.service(prefetcher=SpyPrefetcher())

    served = service.get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.provider.calls == [assets[102]]
    assert world.cache.cached(upcoming) is not None

    following = service.get_next_display_image("family", "kitchen")

    assert following is not None and following.photo.id == upcoming.id
    # Served from the cache; the one new call prefetches the least recently shown photo.
    assert world.provider.calls == [assets[102], assets[0]]


def test_prefetch_makes_no_call_while_apple_is_paused(world: World) -> None:
    shown, upcoming = _served_then_next(world)
    world.pause.pause_for(600.0)

    served = world.service(prefetcher=SpyPrefetcher()).get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == shown.id
    assert world.provider.calls == []
    assert world.cache.cached(upcoming) is None


def test_prefetch_throttle_pauses_apple_for_the_next_request(world: World) -> None:
    shown, upcoming = _served_then_next(world)
    asset = upcoming.source.provider_asset_id  # type: ignore[union-attr]
    world.provider.results[asset] = Throttled("slow down", retry_after=3600.0)
    service = world.service(prefetcher=SpyPrefetcher())

    service.get_next_display_image("family", "kitchen")

    assert world.pause.active()
    following = service.get_next_display_image("family", "kitchen")
    assert following is not None and following.photo.id == shown.id  # cached only
    assert world.provider.calls == [asset]
    assert world.failures.snapshot() == []


@pytest.mark.parametrize(
    "result",
    [ProviderUnavailable("down"), TimeoutError("synthetic"), b"not a jpeg"],
    ids=["provider_unavailable", "unexpected_error", "render_error"],
)
def test_prefetch_failure_is_dropped_and_the_serve_path_tries_again(
    world: World, result: bytes | Exception
) -> None:
    shown, upcoming = _served_then_next(world)
    asset = upcoming.source.provider_asset_id  # type: ignore[union-attr]
    world.provider.results[asset] = result
    service = world.service(prefetcher=SpyPrefetcher())

    served = service.get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == shown.id
    assert world.failures.snapshot() == []
    assert world.history("kitchen") == [shown.id]
    assert world.cache.cached(upcoming) is None

    del world.provider.results[asset]
    following = service.get_next_display_image("family", "kitchen")
    assert following is not None and following.photo.id == upcoming.id
    assert world.provider.calls == [asset, asset]


def test_serving_a_local_photo_submits_no_prefetch(world: World, tmp_path: Path) -> None:
    original = tmp_path / "local.jpg"
    original.write_bytes(_rendition())
    PhotoRepository(world.connection).upsert(
        Photo(
            id="hash-l", library_id="default", source=LocalSource(original), content_hash="hash-l"
        )
    )
    spy = SpyPrefetcher()

    served = world.service(prefetcher=spy).get_next_display_image("default", "kitchen")

    assert served is not None and served.photo.id == "hash-l"
    assert spy.displays == []


def test_a_blocked_prefetch_does_not_hold_up_another_display(world: World) -> None:
    first, second, third = _ordered(world, "asset-a", "asset-b", "asset-c")
    shown = world.add_photo(first, cached=True)
    predicted = world.add_photo(second)
    wanted = world.add_photo(third)
    world.shown("hall", shown)
    world.shown("hall", predicted)
    world.provider.release, world.provider.hold = threading.Event(), second
    executor = ThreadPoolExecutor(max_workers=1)
    service = world.service(prefetcher=Prefetcher(executor))

    try:
        assert service.get_next_display_image("family", "kitchen") is not None
        assert world.provider.started.wait(5)  # kitchen's prefetch is blocked in the provider

        served = service.get_next_display_image("family", "hall")

        assert served is not None and served.photo.id == wanted.id
        assert world.provider.calls == [second, third]
    finally:
        world.provider.release.set()
        executor.shutdown(wait=True)
    assert world.cache.cached(predicted) is not None


def test_prefetch_logs_hold_no_token_asset_or_photo_id(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    first, second, third = _ordered(world, "asset-a", "asset-b", "asset-c")
    world.add_photo(first, cached=True)
    ok = world.add_photo(second)
    failing = world.add_photo(third)
    world.provider.results[third] = ProviderUnavailable("down")
    service = world.service(prefetcher=SpyPrefetcher())
    caplog.set_level(logging.INFO)  # prefetch failures log at INFO

    service.get_next_display_image("family", "kitchen")  # serves first, prefetches second
    service.get_next_display_image("family", "kitchen")  # serves second, prefetches third

    records = [r for r in caplog.records if "display prefetch" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.INFO, logging.INFO]
    lines = [r.getMessage() for r in records]
    assert lines[0].startswith("display prefetch library=family outcome=ok fetch_ms=")
    assert lines[1].startswith("display prefetch library=family outcome=provider_unavailable")
    for secret in (SECRET, first, second, third, ok.id, failing.id):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    ("error", "outcome"),
    [(OSError("disk full"), "store_error"), (RuntimeError("synthetic"), "error")],
)
def test_prefetch_store_failure_is_dropped(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    outcome: str,
) -> None:
    shown, upcoming = _served_then_next(world)
    service = world.service(prefetcher=SpyPrefetcher())
    real_store = world.cache.store

    def store(photo: Photo, jpeg: bytes) -> Path:
        if photo.id == upcoming.id:
            raise error
        return real_store(photo, jpeg)

    monkeypatch.setattr(world.cache, "store", store)
    caplog.set_level(logging.INFO)  # prefetch failures log at INFO

    served = service.get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == shown.id
    assert f"display prefetch library=family outcome={outcome}" in caplog.text
    assert world.failures.snapshot() == []
    assert world.history("kitchen") == [shown.id]


# --- Apple request budget (RM7a) ---------------------------------------------------------


def _spent_budget(world: World) -> RequestBudget:
    budget = RequestBudget(2, 100, monotonic=world.clock)
    budget.record("family")
    budget.record("family")
    return budget


def _budgeted(world: World, budget: RequestBudget) -> PhotoService:
    fetcher = ReferenceFetcher(
        LibraryRepository(world.connection),
        world.cipher,
        world.pause,
        provider_factory=lambda library, token: world.provider,
        budget=budget,
    )
    world.fetchers.append(fetcher)
    return world.service(fetcher)


def test_spent_budget_serves_cached_photos_without_calling_the_provider(world: World) -> None:
    first, second = _ordered(world, "asset-a", "asset-b")
    uncached = world.add_photo(first)
    cached = world.add_photo(second, cached=True)

    served = _budgeted(world, _spent_budget(world)).get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == cached.id
    assert world.provider.calls == []
    assert not world.failures.contains(uncached.id)  # a budget is not the photo's fault


def test_spent_budget_with_an_empty_cache_serves_nothing(world: World) -> None:
    world.add_photo("asset-1")

    service = _budgeted(world, _spent_budget(world))

    assert service.get_next_display_image("family", "kitchen") is None
    assert world.provider.calls == []
    assert world.failures.snapshot() == []


def test_budget_that_frees_lets_the_fetch_through(world: World) -> None:
    photo = world.add_photo("asset-1")
    budget = _spent_budget(world)
    service = _budgeted(world, budget)
    assert service.get_next_display_image("family", "kitchen") is None

    world.clock.t += 3600.0
    served = service.get_next_display_image("family", "kitchen")

    assert served is not None and served.photo.id == photo.id
    assert world.provider.calls == ["asset-1"]


# --- Display repeat window (#177) -------------------------------------------------------


def test_a_repeat_makes_no_prefetch_and_no_provider_call(world: World) -> None:
    shown, upcoming = _served_then_next(world)
    prefetcher = SpyPrefetcher()
    service = PhotoService(
        photo_repository=PhotoRepository(world.connection),
        history_repository=RotationHistoryRepository(world.connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=world.cache,
        display_failures=world.failures,
        reference_fetcher=world.fetcher(),
        prefetcher=prefetcher,
        repeat_window=DisplayRepeatWindow(10, world.clock),
    )
    served = service.get_next_display_image("family", "kitchen")
    assert served is not None and served.photo.id == shown.id
    calls = list(world.provider.calls)  # the one prefetch of the upcoming photo

    world.clock.t += 2.0
    again = service.get_next_display_image("family", "kitchen")

    assert again is not None and again.photo.id == shown.id
    assert again.path == served.path
    assert prefetcher.displays == ["kitchen"]
    assert world.provider.calls == calls
    assert world.history("kitchen") == [shown.id]

    world.clock.t += 8.0
    following = service.get_next_display_image("family", "kitchen")

    assert following is not None and following.photo.id == upcoming.id
    assert world.history("kitchen") == [upcoming.id, shown.id]
