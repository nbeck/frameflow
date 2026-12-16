"""A legacy shared album (`ss`) library end to end (issue #157, ADR-0013, ADR-0014).

The library is added through the CLI, polled by the real worker and served through the
display route. The real provider factory builds the provider; only the HTTP transport is a
fake, so no Apple call is made. Every token, guid, checksum and URL is synthetic.

Every poll is one full listing: no request ever carries a streamCtag (ADR-0013).
"""

import base64
import io
import json
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import FakeTransport, ck_image, ck_jpeg, ss_fixture, ss_response
from frameflow.api.app import app
from frameflow.api.dependencies import get_display_library_id, get_photo_service
from frameflow.cli.main import run
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import Library, reference_photo_id
from frameflow.history import RotationHistoryRepository
from frameflow.providers import ReferenceState
from frameflow.providers.cloudkit import HttpRequest, HttpResponse, UrllibTransport
from frameflow.rotation import RotationEngine
from frameflow.security import LinkCipher
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.services.reference_fetch import ApplePause, ReferenceFetcher
from frameflow.storage import LibraryRepository, PhotoRepository, initialize_database
from frameflow.storage.apple_pause import ApplePauseStore
from frameflow.workers import ReferenceSyncState, ReferenceSyncWorker
from frameflow.workers.reference_sync import REVOKE_CONFIRM_SECONDS

pytestmark = pytest.mark.integration

KEY = b"KEYSYNTH" * 4
SS_TOKEN = "B0SYNTHETICTOKEN_SYNTH"  # noqa: S105 - synthetic
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
COMPUTED_HOST = "p28-sharedstreams.icloud.com"  # what SS_TOKEN's partition characters name
MOVED_HOST = "p42-sharedstreams.icloud.com"  # the host the "moved" fixture answers with
LIBRARY = "streams"
CTAG = "SYNTH-CTAG-0001"  # what a listing answers with; never stored, never sent
NULL_CTAG = {"streamCtag": None}  # the only webstream body the provider may send
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
WEBSTREAM = "/sharedstreams/webstream"
ASSET_URLS = "/sharedstreams/webasseturls"
DOWNLOAD = "/IMG_0001.JPG"


class Clock:
    """Fake monotonic and wall clocks that move together."""

    def __init__(self) -> None:
        self.t = 1000.0

    def monotonic(self) -> float:
        return self.t

    def wall(self) -> datetime:
        return NOW + timedelta(seconds=self.t - 1000.0)


def _listing(photos: int = 1, ctag: str = CTAG) -> dict[str, Any]:
    """The full fixture listing cut to its first `photos` entries."""

    body = ss_fixture("listing_full")
    body["photos"] = body["photos"][:photos]
    body["streamCtag"] = ctag
    return body


def _not_found() -> HttpResponse:
    return ss_response({}, status=404)


@dataclass
class World:
    db_path: Path
    connection: sqlite3.Connection
    cache: DisplayImageCache
    clock: Clock
    pause: ApplePause
    transport: FakeTransport
    state: ReferenceSyncState
    worker: ReferenceSyncWorker
    client: TestClient

    def poll(self) -> str:
        """Run one sync poll now and return its outcome ("" when no poll was recorded)."""

        self.worker.tick(self.connection)  # the first tick only schedules the library
        schedule = self.worker._schedules.get(LIBRARY)
        if schedule is not None:
            schedule.next_due = self.clock.t
            self.worker.tick(self.connection)
        report = self.state.snapshot().get(LIBRARY)
        return report.outcome if report is not None else ""

    def synced(self, photos: int = 1) -> None:
        """A first, applied poll: one full listing at the computed host."""

        self.transport.add("POST", WEBSTREAM, ss_response(_listing(photos)))
        assert self.poll() == "applied"

    def script_fetch(self) -> None:
        self.transport.add("POST", ASSET_URLS, ss_response("asset_urls"))
        self.transport.add("GET", DOWNLOAD, ck_image(ck_jpeg(size=(64, 48))))

    def show(self) -> Any:
        return self.client.get("/displays/kitchen/photo")

    def library(self) -> Library:
        library = LibraryRepository(self.connection).get(LIBRARY)
        assert library is not None
        return library

    def stored_state(self) -> ReferenceState:
        return ReferenceState.from_json(self.library().provider_state)

    def stream_bodies(self) -> list[dict[str, Any]]:
        """The body of every webstream request made so far."""

        paths = [urlsplit(request.url).path for request in self.transport.requests]
        bodies = self.transport.bodies()
        return [body for path, body in zip(paths, bodies, strict=True) if path.endswith(WEBSTREAM)]

    def guids(self) -> set[str]:
        rows = self.connection.execute(
            "SELECT provider_asset_id FROM photos WHERE library_id = ? AND available = 1",
            (LIBRARY,),
        ).fetchall()
        return {row[0] for row in rows}

    def photo_rows(self) -> list[tuple[Any, ...]]:
        rows = self.connection.execute("SELECT * FROM photos ORDER BY id").fetchall()
        return [tuple(row) for row in rows]

    def history(self) -> list[str]:
        events = RotationHistoryRepository(self.connection).recent_for_client(LIBRARY, "kitchen")
        return [event.photo_id for event in events]

    def hosts(self) -> list[str | None]:
        return [urlsplit(request.url).hostname for request in self.transport.requests]


@pytest.fixture
def world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_transport: FakeTransport
) -> Iterator[World]:
    monkeypatch.chdir(tmp_path)  # no real .env is read
    db_path = tmp_path / "data" / "frameflow.db"
    generated = tmp_path / "data" / "generated"
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(db_path))
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(generated))
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", base64.b64encode(KEY).decode())
    monkeypatch.delenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", raising=False)
    connection = initialize_database(db_path)

    # The link goes in the way an operator gives it: on stdin, never on the command line.
    monkeypatch.setattr("sys.stdin", io.StringIO(SS_LINK + "\n"))
    assert run(["library", "add", LIBRARY, "--name", "Streams"]) == 0

    # The real factory builds the provider with its default transport: route that to the fake.
    def routed(_self: UrllibTransport, request: HttpRequest) -> HttpResponse:
        return fake_transport(request)

    monkeypatch.setattr(UrllibTransport, "__call__", routed)

    clock = Clock()
    cipher = LinkCipher(KEY)
    cache = DisplayImageCache(generated, 1920)
    pause = ApplePause(clock.monotonic, clock.wall)
    pause.attach_store(ApplePauseStore(db_path))
    state = ReferenceSyncState()
    worker = ReferenceSyncWorker(
        db_path,
        cipher,
        cache,
        3600.0,
        state,
        pause=pause,
        monotonic=clock.monotonic,
        wall=clock.wall,
        refresh_seconds=100_000.0,
    )
    fetcher = ReferenceFetcher(LibraryRepository(connection), cipher, pause, timeout=5.0)
    service = PhotoService(
        photo_repository=PhotoRepository(connection),
        history_repository=RotationHistoryRepository(connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=cache,
        display_failures=DisplayFailures(),
        reference_fetcher=fetcher,
        prefetcher=None,
    )
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_display_library_id] = lambda: LIBRARY
    try:
        yield World(
            db_path, connection, cache, clock, pause, fake_transport, state, worker, TestClient(app)
        )
    finally:
        app.dependency_overrides.pop(get_photo_service, None)
        app.dependency_overrides.pop(get_display_library_id, None)
        fetcher.close()
        connection.close()


def test_added_library_syncs_then_a_display_request_serves_and_caches(world: World) -> None:
    library = world.library()
    assert library.provider == "ss"
    assert library.link_token_enc is not None and SS_TOKEN not in library.link_token_enc

    world.synced()

    assert world.guids() == {"SYNTH-GUID-0001"}
    assert world.hosts() == [COMPUTED_HOST]
    assert world.transport.bodies() == [NULL_CTAG]  # the first poll lists in full
    assert world.stored_state() == ReferenceState(partition_host=COMPUTED_HOST)
    assert CTAG not in (world.library().provider_state or "")  # the streamCtag is not stored

    world.script_fetch()
    photo_id = reference_photo_id("ss", LIBRARY, "SYNTH-GUID-0001")
    first = world.show()

    assert first.status_code == 200
    assert first.headers["content-type"] == "image/jpeg"
    assert first.headers["x-photo-id"] == photo_id
    assert first.content.startswith(b"\xff\xd8")
    assert world.history() == [photo_id]
    assert len(world.transport.requests) == 3  # listing, URL lookup, download
    assert world.transport.bodies()[1] == {"photoGuids": ["SYNTH-GUID-0001"]}

    second = world.show()  # from the cache: nothing more is scripted, so any request fails

    assert second.status_code == 200
    assert second.content == first.content
    assert world.history() == [photo_id, photo_id]
    assert len(world.transport.requests) == 3


def test_partition_move_is_persisted_and_used_by_later_calls(world: World) -> None:
    world.transport.add("POST", WEBSTREAM, ss_response("moved", status=330))
    world.transport.add("POST", WEBSTREAM, ss_response(_listing()))

    assert world.poll() == "applied"

    assert world.hosts() == [COMPUTED_HOST, MOVED_HOST]
    assert world.stored_state().partition_host == MOVED_HOST

    # The next poll and a display fetch both start at the stored host: no second 330.
    world.transport.add("POST", WEBSTREAM, ss_response(_listing()))
    assert world.poll() == "applied"
    world.script_fetch()
    assert world.show().status_code == 200

    assert world.hosts()[2:4] == [MOVED_HOST, MOVED_HOST]
    assert world.stored_state().partition_host == MOVED_HOST
    assert world.stream_bodies() == [NULL_CTAG] * 3


def test_second_poll_is_one_full_listing_and_changes_nothing(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.synced(photos=3)
    rows = world.photo_rows()
    state = world.stored_state()
    world.transport.add("POST", WEBSTREAM, ss_response(_listing(photos=3)))

    with caplog.at_level(logging.INFO):
        assert world.poll() == "applied"

    assert world.transport.bodies() == [NULL_CTAG, NULL_CTAG]  # one request, no streamCtag
    assert world.photo_rows() == rows
    assert world.stored_state() == state
    assert state.sync_token is None
    assert world.library().status == "ok"
    assert "complete=True assets=3" in caplog.text


def test_a_streamctag_stored_by_an_earlier_build_is_never_sent_and_is_dropped(
    world: World,
) -> None:
    world.synced()
    # What the build before this fix left in the row: the listing's streamCtag as sync_token.
    old = ReferenceState(partition_host=COMPUTED_HOST, sync_token=CTAG).to_json()
    world.connection.execute("UPDATE libraries SET provider_state = ? WHERE id = ?", (old, LIBRARY))
    world.connection.commit()
    assert world.stored_state().sync_token == CTAG
    world.transport.add("POST", WEBSTREAM, ss_response(_listing()))

    assert world.poll() == "applied"

    assert world.stream_bodies() == [NULL_CTAG] * 2
    for request in world.transport.requests:
        assert CTAG.encode() not in (request.body or b"")
        assert CTAG not in request.url
    assert world.stored_state() == ReferenceState(partition_host=COMPUTED_HOST)
    assert CTAG not in (world.library().provider_state or "")


def test_an_album_served_empty_is_held_and_removes_nothing(world: World) -> None:
    # What an album looked like after a request that carried a streamCtag (ADR-0013): 200,
    # no photos. It is a complete listing that would remove everything, so it is held.
    world.synced(photos=3)
    rows = world.photo_rows()
    world.transport.add("POST", WEBSTREAM, ss_response("listing_empty"))

    assert world.poll() == "held_anomaly"

    library = world.library()
    assert (library.status, library.status_detail) == ("degraded", "anomaly")
    assert world.photo_rows() == rows
    assert world.stream_bodies() == [NULL_CTAG] * 2


def test_throttled_fetch_stores_the_pause(world: World) -> None:
    world.synced()
    world.transport.add("POST", ASSET_URLS, ss_response({}, 429, {"retry-after": "600"}))

    assert world.show().status_code == 503  # nothing cached, and the fetch was throttled

    assert world.pause.active()
    stored = ApplePauseStore(world.db_path).load()
    assert stored is not None
    assert stored[0] == world.clock.wall() + timedelta(seconds=600)
    restarted = ApplePause(world.clock.monotonic, world.clock.wall)
    restarted.attach_store(ApplePauseStore(world.db_path))
    assert restarted.active()  # a restart keeps the pause

    # While paused, neither a display request nor a due poll calls the provider.
    assert world.show().status_code == 503
    world.poll()
    assert len(world.transport.requests) == 2
    assert world.history() == []


def test_throttled_poll_pauses_and_marks_the_library(world: World) -> None:
    world.synced()
    world.transport.add("POST", WEBSTREAM, ss_response({}, 503, {"retry-after": "900"}))

    assert world.poll() == "throttled"

    assert world.library().status == "throttled"
    assert world.pause.active()
    assert ApplePauseStore(world.db_path).load() is not None
    assert world.guids() == {"SYNTH-GUID-0001"}
    assert len(world.transport.requests) == 2  # one request: a throttled listing is not retried


def test_two_revoked_polls_purge_an_ss_library(world: World) -> None:
    world.synced()
    world.script_fetch()
    assert world.show().status_code == 200
    cache_folder = world.cache.path_for(
        PhotoRepository(world.connection).list_all(LIBRARY)[0]
    ).parents[1]
    assert cache_folder.name == LIBRARY and cache_folder.is_dir()
    link = world.library().link_token_enc

    # Each poll is one full listing; it answers 404 at the confirmed host.
    world.transport.add("POST", WEBSTREAM, _not_found())
    assert world.poll() == "link_revoked"

    library = world.library()
    assert (library.status, library.status_detail) == ("degraded", "link_revoked")
    assert world.guids() == {"SYNTH-GUID-0001"}  # one 404 purges nothing
    assert cache_folder.is_dir()

    world.clock.t += REVOKE_CONFIRM_SECONDS
    world.transport.add("POST", WEBSTREAM, _not_found())
    world.poll()

    library = world.library()
    assert (library.status, library.status_detail) == ("revoked", "link_revoked")
    assert library.link_token_enc == link  # kept, so set-link can still be told apart
    assert library.provider_state is None
    assert world.photo_rows() == []
    assert world.history() == []
    assert not cache_folder.exists()
    assert world.show().status_code == 503
    assert world.hosts()[3:] == [COMPUTED_HOST] * 2
    assert world.stream_bodies() == [NULL_CTAG] * 3


def test_revoke_status_at_unconfirmed_host_is_not_a_revoke(world: World) -> None:
    # A new library: no listing has confirmed the computed host yet.
    for _ in range(2):
        world.transport.add("POST", WEBSTREAM, _not_found())
        assert world.poll() == "failed"
        world.clock.t += REVOKE_CONFIRM_SECONDS

    library = world.library()
    assert (library.status, library.status_detail) == ("ok", None)
    assert library.provider_state is None


def test_revoke_status_after_a_partition_move_is_not_a_revoke(world: World) -> None:
    world.synced()

    # The album moved, and the new host answers 404: that host was never confirmed.
    for _ in range(2):
        world.transport.add("POST", WEBSTREAM, ss_response("moved", status=330))
        world.transport.add("POST", WEBSTREAM, _not_found())
        assert world.poll() == "failed"
        world.clock.t += REVOKE_CONFIRM_SECONDS

    assert world.library().status == "ok"
    assert world.guids() == {"SYNTH-GUID-0001"}
    assert world.stored_state().partition_host == COMPUTED_HOST  # a failed poll writes nothing
    assert world.hosts()[1:] == [COMPUTED_HOST, MOVED_HOST] * 2


def test_mostly_replaced_listing_is_held_until_accept_sync(world: World) -> None:
    world.synced(photos=3)
    rows = world.photo_rows()
    replaced = _listing(photos=3, ctag="SYNTH-CTAG-0002")
    for index, entry in enumerate(replaced["photos"][1:], start=4):
        entry["photoGuid"] = f"SYNTH-GUID-000{index}"  # two of three photos are new guids
    body = json.dumps(replaced)

    def script_changed_poll() -> None:
        world.transport.add("POST", WEBSTREAM, ss_response(json.loads(body)))  # one full listing

    script_changed_poll()
    assert world.poll() == "held_anomaly"

    library = world.library()
    assert (library.status, library.status_detail) == ("degraded", "anomaly")
    assert world.photo_rows() == rows

    assert LibraryRepository(world.connection).accept_sync(LIBRARY)
    script_changed_poll()
    assert world.poll() == "applied"

    assert world.guids() == {"SYNTH-GUID-0001", "SYNTH-GUID-0004", "SYNTH-GUID-0005"}
    assert world.stored_state() == ReferenceState(partition_host=COMPUTED_HOST)
    assert world.stream_bodies() == [NULL_CTAG] * 3
    library = world.library()
    assert (library.status, library.status_detail) == ("ok", None)
