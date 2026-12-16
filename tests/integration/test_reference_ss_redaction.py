"""Nothing private from a legacy shared album reaches a log, the database, /status or an error.

Every value Apple could send that must stay private (album name, people's names, captions,
guids, checksums, signed download URLs) and the link token hold the word MARKER. The test
runs a sync with a partition move, display requests, a failed download, a malformed
listing and a throttle through the real worker and display route, then raises every provider
error directly. Only the cells the design stores on purpose (issue #157, ADR-0013) may hold a
marker: each photo row's guid, and its rendition checksum (which is also its change tag). No
Apple call; synthetic values only.
"""

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import FakeTransport, ck_image, ss_fixture, ss_response
from frameflow.api.app import app
from frameflow.api.dependencies import (
    get_display_failures,
    get_display_image_cache,
    get_display_library_id,
    get_library_repository,
    get_photo_service,
    get_reference_sync_state,
    get_request_budget,
    get_settings,
)
from frameflow.config import Settings
from frameflow.derivatives import DisplayFailures, DisplayImageCache
from frameflow.domain import Library
from frameflow.history import RotationHistoryRepository
from frameflow.providers import ReferenceProviderError, ReferenceState
from frameflow.providers.cloudkit import HttpRequest, HttpResponse, TransportError, UrllibTransport
from frameflow.rotation import RotationEngine
from frameflow.security import LinkCipher
from frameflow.security.share_link import parse_share_link
from frameflow.services import PhotoService
from frameflow.services.photo_selection import PhotoSelectionService
from frameflow.services.reference_fetch import (
    ApplePause,
    ReferenceFetcher,
    get_apple_pause,
    reference_provider_factory,
)
from frameflow.services.request_budget import RequestBudget
from frameflow.storage import LibraryRepository, PhotoRepository, initialize_database
from frameflow.storage.apple_pause import ApplePauseStore
from frameflow.workers import ReferenceSyncState, ReferenceSyncWorker

pytestmark = pytest.mark.integration

KEY = b"KEYSYNTH" * 4
TOKEN = "B0MARKERTOKEN_MARKERTOKEN"  # noqa: S105 - synthetic
LIBRARY = "streams"
WEBSTREAM = "/sharedstreams/webstream"
ASSET_URLS = "/sharedstreams/webasseturls"
DOWNLOAD = "/IMG_0001.JPG"
# The cells that hold a guid or a checksum by design: a later fetch and change detection
# need them.
STORED_ON_PURPOSE = {
    ("photos", "provider_asset_id"),
    ("photos", "rendition_checksum"),
    ("photos", "change_tag"),
}


def _marked(name: str) -> dict[str, Any]:
    """A fixture with every synthetic value turned into a marker."""

    text = json.dumps(ss_fixture(name)).replace("SYNTH", "MARKER").replace("synth", "marker")
    body: dict[str, Any] = json.loads(text)
    return body


def _listing() -> dict[str, Any]:
    body = _marked("listing_full")
    body["photos"] = body["photos"][:2]  # the streamCtag stays a marker: it is never stored
    return body


def _asset_urls() -> dict[str, Any]:
    """Signed URLs for either photo's rendition, so the test does not depend on pick order."""

    body = _marked("asset_urls")
    body["items"]["marker-sum-bbbb"] = body["items"]["marker-sum-aaaa"]
    return body


def _leaks(text: str) -> bool:
    return "marker" in text.lower()


def _error_texts(exc: BaseException) -> list[str]:
    """str and repr of an error, its arguments and everything chained to it."""

    texts: list[str] = []
    seen: BaseException | None = exc
    while seen is not None:
        texts += [str(seen), repr(seen), repr(seen.args), repr(vars(seen))]
        seen = seen.__cause__ or seen.__context__
    return texts


def test_nothing_private_reaches_logs_database_status_or_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_transport: FakeTransport,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    db_path = tmp_path / "frameflow.db"
    connection = initialize_database(db_path)
    cipher = LinkCipher(KEY)
    libraries = LibraryRepository(connection)
    libraries.add_reference(
        Library(
            id=LIBRARY,
            name="Streams",
            provider="ss",
            link_token_enc=cipher.encrypt(LIBRARY, TOKEN),
        ),
        10,
    )

    def routed(_self: UrllibTransport, request: HttpRequest) -> HttpResponse:
        return fake_transport(request)

    monkeypatch.setattr(UrllibTransport, "__call__", routed)

    cache = DisplayImageCache(tmp_path / "generated", 1920)
    failures = DisplayFailures()
    budget = RequestBudget(120, 600)
    pause = ApplePause()
    pause.attach_store(ApplePauseStore(db_path))
    state = ReferenceSyncState()
    worker = ReferenceSyncWorker(
        db_path, cipher, cache, 3600.0, state, pause=pause, budget=budget, refresh_seconds=1e6
    )
    fetcher = ReferenceFetcher(libraries, cipher, pause, timeout=5.0, budget=budget)
    service = PhotoService(
        photo_repository=PhotoRepository(connection),
        history_repository=RotationHistoryRepository(connection),
        selection_service=PhotoSelectionService(RotationEngine()),
        display_images=cache,
        display_failures=failures,
        reference_fetcher=fetcher,
        prefetcher=None,
    )
    settings = Settings(photo_library=str(tmp_path), link_key=None)
    app.dependency_overrides[get_photo_service] = lambda: service
    app.dependency_overrides[get_display_library_id] = lambda: LIBRARY
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_library_repository] = lambda: libraries
    app.dependency_overrides[get_reference_sync_state] = lambda: state
    app.dependency_overrides[get_display_failures] = lambda: failures
    app.dependency_overrides[get_request_budget] = lambda: budget
    app.dependency_overrides[get_apple_pause] = lambda: pause
    app.dependency_overrides[get_display_image_cache] = lambda: cache
    client = TestClient(app)
    add = fake_transport.add
    responses: list[str] = []

    def poll() -> str:
        worker.tick(connection)  # the first tick only schedules the library
        worker._schedules[LIBRARY].next_due = 0.0
        worker.tick(connection)
        return state.snapshot()[LIBRARY].outcome

    def show() -> int:
        response = client.get("/displays/kitchen/photo")
        responses.append(repr(sorted(response.headers.items())))
        if response.headers["content-type"] != "image/jpeg":
            responses.append(response.text)
        return response.status_code

    try:
        # A first sync that follows a partition move, then a display request that fetches.
        add("POST", WEBSTREAM, ss_response(_marked("moved"), status=330))
        add("POST", WEBSTREAM, ss_response(_listing()))
        assert poll() == "applied"
        add("POST", ASSET_URLS, ss_response(_asset_urls()))
        add("GET", DOWNLOAD, ck_image())
        assert show() == 200

        # The other photo's download fails; the cached photo is served instead.
        add("POST", ASSET_URLS, ss_response(_asset_urls()))
        add("GET", DOWNLOAD, HttpResponse(500, {}, b"MARKER download failure page"))
        assert show() == 200

        # Two malformed listings (each poll is one request), then a throttle.
        add("POST", WEBSTREAM, HttpResponse(200, {}, b"<html>MARKER not json</html>"))
        assert poll() == "failed"
        add("POST", WEBSTREAM, ss_response({"photos": "MARKER not a list"}))
        assert poll() == "failed"
        add("POST", WEBSTREAM, ss_response({"error": "MARKER"}, 429, {"retry-after": "120"}))
        assert poll() == "throttled"
        assert show() == 200  # paused: served from the cache with no request
        responses.append(client.get("/status").text)

        # Every error the provider can raise, straight from the provider the factory builds.
        row = libraries.get(LIBRARY)
        assert row is not None
        provider = reference_provider_factory(None)(row, TOKEN)
        confirmed = ReferenceState.from_json(row.provider_state)
        guid, checksum = "MARKER-GUID-0001", "marker-sum-aaaa"
        off_host = _asset_urls()
        off_host["items"][checksum]["url_location"] = "marker.example.com"
        token_url = f"https://p01-sharedstreams.icloud.com/{TOKEN}{WEBSTREAM}"
        errors: list[str] = []

        def raises(*script: tuple[str, str, HttpResponse | BaseException], fetch: bool) -> None:
            for method, suffix, response in script:
                add(method, suffix, response)
            with pytest.raises(ReferenceProviderError) as caught:
                if fetch:
                    provider.fetch_rendition(guid, rendition_checksum=checksum)
                else:
                    provider.list_changes(confirmed)
            errors.extend(_error_texts(caught.value))

        not_found = ss_response({"reason": "MARKER"}, status=404)
        gone = ck_image(b"MARKER", status=403)
        raises(("POST", WEBSTREAM, not_found), fetch=False)
        raises(("POST", WEBSTREAM, ss_response({}, 429, {"retry-after": "5"})), fetch=False)
        raises(("POST", WEBSTREAM, HttpResponse(200, {}, b"MARKER")), fetch=False)
        raises(("POST", WEBSTREAM, ss_response({"photos": "MARKER"})), fetch=False)
        bad_move = ss_response({"X-Apple-MMe-Host": "marker.example.com"}, status=330)
        raises(("POST", WEBSTREAM, bad_move), fetch=False)
        raises(("POST", WEBSTREAM, TransportError(f"cannot reach {token_url}")), fetch=False)
        raises(("POST", ASSET_URLS, ss_response(_marked("asset_urls_missing"))), fetch=True)
        raises(
            ("POST", ASSET_URLS, ss_response(_asset_urls())),
            ("GET", DOWNLOAD, gone),
            ("POST", ASSET_URLS, ss_response(_asset_urls())),
            ("GET", DOWNLOAD, gone),
            fetch=True,
        )
        raises(("POST", ASSET_URLS, ss_response(off_host)), fetch=True)
        raises(
            ("POST", ASSET_URLS, ss_response(_asset_urls())),
            ("GET", DOWNLOAD, HttpResponse(500, {}, b"MARKER")),
            fetch=True,
        )
        errors.append(repr(provider))
        for call in (
            lambda: reference_provider_factory(None)(row, "MARKER token that fits no rule"),
            lambda: parse_share_link(f"https://www.icloud.com/sharedalbum/#{TOKEN};MARKER"),
            lambda: parse_share_link(f"http://www.icloud.com/sharedalbum/#{TOKEN}"),
        ):
            with pytest.raises(ValueError) as refused:  # the text is scanned below
                call()
            errors.extend(_error_texts(refused.value))
        link = parse_share_link(f"https://www.icloud.com/sharedalbum/#{TOKEN}")
        errors += [repr(link), str(link)]

        # The scan is not vacuous: the markers were sent, received and (where meant) stored.
        assert all(TOKEN in request.url for request in fake_transport.requests[:2])
        assert "MARKERCAPTION" in json.dumps(_listing())
        assert "MARKER-CTAG" in json.dumps(_listing())
        sent = [request.body or b"" for request in fake_transport.requests]
        assert not [body for body in sent if b"CTAG" in body]  # no streamCtag is ever sent
        assert "sharedstreams listing library=streams complete=True assets=2" in caplog.text
        assert len(errors) > 40

        assert not _leaks(caplog.text)
        for record in caplog.records:
            assert not _leaks(repr(record.args)), record.name
        for text in responses + errors:
            assert not _leaks(text), text
        stored_on_purpose = _scan_database(connection)
        assert stored_on_purpose == {"MARKER-GUID-0001", "MARKER-GUID-0002"} | {
            "marker-sum-aaaa",
            "marker-sum-bbbb",
        }
        for path in db_path.parent.glob("frameflow.db*"):
            assert TOKEN.encode() not in path.read_bytes(), path.name
    finally:
        app.dependency_overrides.clear()
        fetcher.close()
        connection.close()


def _scan_database(connection: sqlite3.Connection) -> set[str]:
    """Fail on a marker in any cell of any table; return the ones stored on purpose."""

    allowed: set[str] = set()
    tables = [
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    ]
    assert {"libraries", "photos", "photo_history", "apple_pause"} <= set(tables)
    for table in tables:
        cursor = connection.execute(f'SELECT * FROM "{table}"')  # noqa: S608 - schema names
        columns = [column[0] for column in cursor.description]
        for row in cursor.fetchall():
            for column, value in zip(columns, row, strict=True):
                if not _leaks(str(value)):
                    continue
                assert (table, column) in STORED_ON_PURPOSE, f"marker in {table}.{column}"
                allowed.add(str(value))
    return allowed
