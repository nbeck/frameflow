"""ReferenceSynchronizer (RM5b): ADR-0013 rules, anomaly guard, outcomes, cache cleanup.

Everything runs against a fake ReferenceProvider: no network, synthetic IDs only.
"""

import ast
import logging
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import frameflow.services.reference_synchronizer as module
from frameflow.derivatives import DisplayImageCache
from frameflow.domain import (
    DisplayEvent,
    Library,
    Photo,
    ReferenceSource,
    reference_photo_id,
)
from frameflow.history import RotationHistoryRepository
from frameflow.providers import (
    LinkRevoked,
    ProviderUnavailable,
    ReferenceAsset,
    ReferenceListing,
    ReferenceState,
    RenditionRef,
    Throttled,
)
from frameflow.services import (
    ReferenceSynchronizer,
    ReferenceSyncOutcome,
    ReferenceSyncResult,
)
from frameflow.services.reference_synchronizer import image_format
from frameflow.storage import (
    LibraryRepository,
    PhotoRepository,
    initialize_database,
    open_existing,
)

pytestmark = pytest.mark.unit

LINK_ENC = "AQ==synthetic-ciphertext"
SECRET = "SYNTHLINKTOKEN0123456789"  # noqa: S105 - synthetic
SYNC_1 = "sync-1"
SYNC_2 = "sync-2"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
TAKEN = datetime(2020, 5, 1, 9, 30, tzinfo=UTC)
ADDED = datetime(2021, 6, 2, 10, 0, tzinfo=UTC)


@dataclass
class FakeProvider:
    """A ReferenceProvider that returns queued listings or raises queued errors."""

    results: list[ReferenceListing | Exception] = field(default_factory=list)
    states: list[ReferenceState] = field(default_factory=list)
    provider: str = "ck"

    def list_changes(self, state: ReferenceState) -> ReferenceListing:
        self.states.append(state)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def fetch_rendition(
        self, provider_asset_id: str, *, rendition_checksum: str | None = None
    ) -> bytes:  # pragma: no cover - unused
        raise AssertionError("RM5b never fetches renditions")


@dataclass
class World:
    db_path: Path
    connection: sqlite3.Connection
    cache: DisplayImageCache
    cache_root: Path
    synchronizer: ReferenceSynchronizer

    def library(self, slug: str = "smiths") -> Library:
        library = LibraryRepository(self.connection).get(slug)
        assert library is not None
        return library

    def rows(self, slug: str = "smiths") -> dict[str, tuple[str, bool]]:
        """asset ID -> (photo ID, available)."""

        return {
            row.provider_asset_id: (row.photo_id, row.available)
            for row in PhotoRepository(self.connection).reference_rows(slug)
        }

    def sync(
        self, provider: FakeProvider, slug: str = "smiths", **kwargs: object
    ) -> ReferenceSyncResult:
        return self.synchronizer.sync(self.library(slug), provider, **kwargs)  # type: ignore[arg-type]

    def cache_file(self, asset_id: str, slug: str = "smiths") -> Path:
        photo_id = reference_photo_id("ck", slug, asset_id)
        path = self.cache.path_for(
            Photo(id=photo_id, library_id=slug, source=ReferenceSource("ck", asset_id))
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"jpeg")
        return path

    def history(self, asset_id: str, slug: str = "smiths") -> None:
        photo_id = reference_photo_id("ck", slug, asset_id)
        RotationHistoryRepository(self.connection).record(
            slug, DisplayEvent(photo_id=photo_id, client_id="frame-1", displayed_at=NOW)
        )

    def set_status(self, slug: str, status: str, detail: str | None) -> None:
        self.connection.execute(
            "UPDATE libraries SET status = ?, status_detail = ? WHERE id = ?",
            (status, detail, slug),
        )
        self.connection.commit()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    db_path = tmp_path / "frameflow.db"
    initialize_database(db_path).close()
    connection = open_existing(db_path)
    libraries = LibraryRepository(connection)
    for slug in ("smiths", "joneses"):
        libraries.add_reference(
            Library(id=slug, name=slug, provider="ck", link_token_enc=LINK_ENC), 10
        )
    cache_root = tmp_path / "generated"
    cache = DisplayImageCache(cache_root, 1920)
    yield World(
        db_path,
        connection,
        cache,
        cache_root,
        ReferenceSynchronizer(connection, cache, lambda: NOW),
    )
    connection.close()


def asset(
    asset_id: str,
    *,
    checksum: str = "sum-1",
    tag: str = "tag-1",
    uti: str = "public.heic",
    taken_at: datetime | None = TAKEN,
    added_at: datetime | None = ADDED,
) -> ReferenceAsset:
    return ReferenceAsset(
        provider_asset_id=asset_id,
        original_type=uti,
        width=4032,
        height=3024,
        rendition=RenditionRef("resJPEGLarge", checksum, 123456, 2048, 1536),
        change_tag=tag,
        taken_at=taken_at,
        added_at=added_at,
        orientation=1,
    )


def listing(
    *assets: ReferenceAsset,
    removed: tuple[str, ...] = (),
    complete: bool = False,
    token: str = SYNC_2,
    skipped_videos: int = 0,
) -> ReferenceListing:
    return ReferenceListing(
        assets=assets,
        removed=frozenset(removed),
        complete=complete,
        state=ReferenceState(zone_name="zone", sync_token=token),
        skipped_videos=skipped_videos,
        skipped_live_video_parts=0,
        fingerprint_mismatches=0,
    )


def seed(world: World, *asset_ids: str, slug: str = "smiths") -> None:
    """Store available rows through a first sync."""

    result = world.sync(
        FakeProvider([listing(*(asset(i) for i in asset_ids), complete=True, token=SYNC_1)]),
        slug,
    )
    assert result.outcome is ReferenceSyncOutcome.APPLIED


# Plan section 6: ADR-0013 rules through the synchronizer


def test_new_asset_inserted(world: World) -> None:
    result = world.sync(FakeProvider([listing(asset("a1"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.inserted == 1
    assert world.rows() == {"a1": (reference_photo_id("ck", "smiths", "a1"), True)}
    library = world.library()
    assert library.status == "ok"
    assert ReferenceState.from_json(library.provider_state).sync_token == SYNC_2
    assert library.last_synced_at == NOW


def test_unchanged_asset_keeps_cache(world: World) -> None:
    seed(world, "a1")
    path = world.cache_file("a1")

    result = world.sync(FakeProvider([listing(asset("a1"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.cache_files_deleted == 0
    assert path.exists()


def test_checksum_change_deletes_cache(world: World) -> None:
    seed(world, "a1", "a2")
    changed = world.cache_file("a1")
    unchanged = world.cache_file("a2")

    result = world.sync(FakeProvider([listing(asset("a1", checksum="sum-2"), asset("a2"))]))

    assert result.updated == 1  # a2 is unchanged (#167)
    assert result.cache_files_deleted == 1
    assert not changed.exists()
    assert unchanged.exists()
    assert world.rows()["a1"][1] is True


def test_change_tag_change_deletes_cache(world: World) -> None:
    seed(world, "a1")
    path = world.cache_file("a1")

    result = world.sync(FakeProvider([listing(asset("a1", tag="tag-2"))]))

    assert result.cache_files_deleted == 1
    assert not path.exists()


def test_removed_with_history_kept_unavailable(world: World) -> None:
    seed(world, "a1", "a2", "a3")
    world.history("a1")
    path = world.cache_file("a1")

    result = world.sync(FakeProvider([listing(removed=("a1",))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.removed_kept == 1
    assert world.rows()["a1"][1] is False
    assert not path.exists()


def test_removed_without_history_deleted(world: World) -> None:
    seed(world, "a1", "a2", "a3")
    path = world.cache_file("a1")

    result = world.sync(FakeProvider([listing(removed=("a1",))]))

    assert result.removed_deleted == 1
    assert "a1" not in world.rows()
    assert not path.exists()


def test_full_listing_absence_removes(world: World) -> None:
    seed(world, "a1", "a2", "a3")

    result = world.sync(FakeProvider([listing(asset("a1"), asset("a2"), complete=True)]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.removals == 1
    assert result.removed_deleted == 1
    assert set(world.rows()) == {"a1", "a2"}


def test_incremental_absence_is_not_removal(world: World) -> None:
    seed(world, "a1", "a2", "a3")

    result = world.sync(FakeProvider([listing(asset("a1"))]))

    assert result.removals == 0
    assert set(world.rows()) == {"a1", "a2", "a3"}


def test_reappear_restores_with_history(world: World) -> None:
    seed(world, "a1", "a2", "a3")
    world.history("a1")
    world.sync(FakeProvider([listing(removed=("a1",))]))

    result = world.sync(FakeProvider([listing(asset("a1"))]))

    assert result.reappeared == 1
    assert world.rows()["a1"] == (reference_photo_id("ck", "smiths", "a1"), True)


def test_reappear_after_delete_same_id(world: World) -> None:
    seed(world, "a1", "a2", "a3")
    before = world.rows()["a1"][0]
    world.sync(FakeProvider([listing(removed=("a1",))]))
    assert "a1" not in world.rows()

    result = world.sync(FakeProvider([listing(asset("a1"))]))

    assert result.inserted == 1
    assert world.rows()["a1"] == (before, True)


def test_unknown_removed_id_ignored(world: World) -> None:
    seed(world, "a1")

    result = world.sync(FakeProvider([listing(removed=("never-seen",))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.removals == 0
    assert result.removed_kept + result.removed_deleted == 0
    assert set(world.rows()) == {"a1"}


def test_asset_and_removed_counts_as_present(world: World) -> None:
    seed(world, "a1")

    result = world.sync(FakeProvider([listing(asset("a1"), removed=("a1",))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.removals == 0
    assert world.rows()["a1"][1] is True


def test_failed_poll_changes_nothing(world: World, caplog: pytest.LogCaptureFixture) -> None:
    seed(world, "a1")
    before = world.library()

    with caplog.at_level(logging.WARNING, logger="frameflow.services.reference_sync"):
        result = world.sync(FakeProvider([ProviderUnavailable("listing failed", status=503)]))

    assert result.outcome is ReferenceSyncOutcome.FAILED
    assert world.library() == before
    assert set(world.rows()) == {"a1"}
    assert "ProviderUnavailable" in caplog.text


def test_other_libraries_untouched(world: World) -> None:
    seed(world, "b1", slug="joneses")
    joneses = world.library("joneses")

    world.sync(FakeProvider([listing(asset("a1"), complete=True)]))

    assert world.library("joneses") == joneses
    assert set(world.rows("joneses")) == {"b1"}


def test_rollback_keeps_cache_files(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(world, "a1")
    path = world.cache_file("a1")

    def fail(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(PhotoRepository, "apply_reference_changes", fail)
    result = world.sync(FakeProvider([listing(asset("a1", checksum="sum-2"))]))

    assert result.outcome is ReferenceSyncOutcome.FAILED
    assert path.exists()


# Anomaly guard


def test_guard_holds_over_half(world: World, caplog: pytest.LogCaptureFixture) -> None:
    seed(world, "a1", "a2", "a3", "a4")
    before = world.library()

    with caplog.at_level(logging.WARNING, logger="frameflow.services.reference_sync"):
        result = world.sync(FakeProvider([listing(removed=("a1", "a2", "a3"))]))

    assert result.outcome is ReferenceSyncOutcome.HELD_ANOMALY
    assert (result.stored_available, result.removals) == (4, 3)
    assert set(world.rows()) == {"a1", "a2", "a3", "a4"}
    library = world.library()
    assert (library.status, library.status_detail) == ("degraded", "anomaly")
    assert library.provider_state == before.provider_state
    assert library.last_synced_at == before.last_synced_at
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "remove 3 of 4" in warnings[0].getMessage()
    for asset_id in ("a1", "a2", "a3"):
        assert asset_id not in caplog.text


def test_guard_allows_exactly_half(world: World) -> None:
    seed(world, "a1", "a2", "a3", "a4")

    result = world.sync(FakeProvider([listing(removed=("a1", "a2"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.removed_deleted == 2


def test_guard_counts_full_listing_absence(world: World) -> None:
    seed(world, "a1", "a2", "a3")

    result = world.sync(FakeProvider([listing(asset("a1"), complete=True)]))

    assert result.outcome is ReferenceSyncOutcome.HELD_ANOMALY
    assert result.complete is True
    assert set(world.rows()) == {"a1", "a2", "a3"}


def test_guard_ignores_unavailable_rows(world: World) -> None:
    # Two unavailable rows kept for history are neither in N nor in R.
    seed(world, "a1", "a2", "a3", "a4")
    world.history("a1")
    world.history("a2")
    world.sync(FakeProvider([listing(removed=("a1", "a2"))]))

    result = world.sync(FakeProvider([listing(removed=("a1", "a2", "a3"))]))

    assert (result.stored_available, result.removals) == (2, 1)
    assert result.outcome is ReferenceSyncOutcome.APPLIED


def test_first_sync_is_never_held(world: World) -> None:
    result = world.sync(FakeProvider([listing(removed=("x",), complete=True)]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.stored_available == 0


def test_guard_recomputed_and_clears(world: World) -> None:
    seed(world, "a1", "a2", "a3")
    provider = FakeProvider([listing(removed=("a1", "a2")), listing(asset("a1"))])

    assert world.sync(provider).outcome is ReferenceSyncOutcome.HELD_ANOMALY
    result = world.sync(provider)

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    library = world.library()
    assert (library.status, library.status_detail) == ("ok", None)


def test_accept_sync_bypasses_once(world: World) -> None:
    seed(world, "a1", "a2", "a3", "a4", "a5", "a6")
    held = FakeProvider([listing(removed=("a1", "a2", "a3", "a4"))])
    assert world.sync(held).outcome is ReferenceSyncOutcome.HELD_ANOMALY
    assert LibraryRepository(world.connection).accept_sync("smiths")

    applied = world.sync(FakeProvider([listing(removed=("a1", "a2", "a3", "a4"))]))

    assert applied.outcome is ReferenceSyncOutcome.APPLIED
    assert set(world.rows()) == {"a5", "a6"}
    assert world.library().status_detail is None
    # Consumed: the next large removal is held again.
    again = world.sync(FakeProvider([listing(removed=("a5", "a6"))]))
    assert again.outcome is ReferenceSyncOutcome.HELD_ANOMALY


# Provider outcomes


def test_throttled_sets_status_and_until(world: World) -> None:
    seed(world, "a1")
    before = world.library()

    result = world.sync(FakeProvider([Throttled("slow down", retry_after=300, status=429)]))

    assert result.outcome is ReferenceSyncOutcome.THROTTLED
    assert result.throttled_until == NOW + timedelta(seconds=300)
    library = world.library()
    assert library.status == "throttled"
    assert library.throttled_until == NOW + timedelta(seconds=300)
    assert library.provider_state == before.provider_state


def test_throttled_waits_at_least_a_minute(world: World) -> None:
    result = world.sync(FakeProvider([Throttled("slow down", retry_after=0)]))

    assert result.throttled_until == NOW + timedelta(seconds=60)


def test_throttled_keeps_accepted_anomaly(world: World) -> None:
    world.set_status("smiths", "degraded", "anomaly-accepted")

    world.sync(FakeProvider([Throttled("slow down", retry_after=60)]))

    assert world.library().status_detail == "anomaly-accepted"


def test_link_revoked_degrades(world: World) -> None:
    seed(world, "a1")

    result = world.sync(FakeProvider([LinkRevoked("gone", status=404)]))

    assert result.outcome is ReferenceSyncOutcome.LINK_REVOKED
    library = world.library()
    assert (library.status, library.status_detail) == ("degraded", "link_revoked")
    assert world.rows()["a1"][1] is True  # the purge is RM7


def test_link_changed_mid_poll_discarded(world: World) -> None:
    stale = world.library()
    LibraryRepository(world.connection).set_link("smiths", "AQ==other-ciphertext")

    result = world.synchronizer.sync(stale, FakeProvider([listing(asset("a1"))]))

    assert result.outcome is ReferenceSyncOutcome.LINK_CHANGED
    assert world.rows() == {}


def test_library_removed_mid_poll(world: World) -> None:
    stale = world.library()
    LibraryRepository(world.connection).remove_with_data("smiths")

    result = world.synchronizer.sync(stale, FakeProvider([listing(asset("a1"))]))

    assert result.outcome is ReferenceSyncOutcome.LIBRARY_GONE


def test_full_relist_drops_sync_token(world: World) -> None:
    seed(world, "a1")
    provider = FakeProvider([listing(asset("a1"), complete=True), listing(asset("a1"))])

    world.sync(provider, full_relist=True)
    world.sync(provider)

    assert provider.states[0].sync_token is None
    assert provider.states[0].zone_name == "zone"
    assert provider.states[1].sync_token == SYNC_2


def test_bad_provider_state_fails(world: World) -> None:
    world.connection.execute("UPDATE libraries SET provider_state = '[1]' WHERE id = 'smiths'")
    world.connection.commit()
    provider = FakeProvider([listing(asset("a1"))])

    result = world.sync(provider)

    assert result.outcome is ReferenceSyncOutcome.FAILED
    assert provider.states == []


def test_errors_are_redacted(world: World, caplog: pytest.LogCaptureFixture) -> None:
    error = RuntimeError(f"boom at https://example.test/a?token={SECRET} for {SECRET}")

    with caplog.at_level(logging.WARNING, logger="frameflow.services.reference_sync"):
        result = world.sync(FakeProvider([error]), secrets=[SECRET])

    assert result.outcome is ReferenceSyncOutcome.FAILED
    assert SECRET not in caplog.text
    assert "RuntimeError" in caplog.text


def test_error_urls_never_logged(world: World, caplog: pytest.LogCaptureFixture) -> None:
    signed_url = "https://cvws.example.invalid/x?sig=SYNTH"
    error = RuntimeError(f"fetch failed: {signed_url} and HTTP://other.example.invalid/{SECRET}")

    with caplog.at_level(logging.WARNING, logger="frameflow.services.reference_sync"):
        result = world.sync(FakeProvider([error]), secrets=[SECRET])

    assert result.outcome is ReferenceSyncOutcome.FAILED
    assert signed_url not in caplog.text
    assert "cvws.example.invalid" not in caplog.text
    assert "sig=SYNTH" not in caplog.text
    assert "other.example.invalid" not in caplog.text
    assert SECRET not in caplog.text
    assert "<url>" in caplog.text


def test_skipped_counts_reported(world: World) -> None:
    result = world.sync(FakeProvider([listing(asset("a1"), skipped_videos=2)]))

    assert result.skipped_videos == 2


# Row values


@pytest.mark.parametrize(
    ("uti", "expected"),
    [
        ("public.jpeg", "JPEG"),
        ("public.heic", "HEIC"),
        ("PUBLIC.PNG", "PNG"),
        ("com.compuserve.gif", "GIF"),
        ("com.adobe.raw-image", "RAW-IMAGE"),
        ("", "UNKNOWN"),
    ],
)
def test_image_format(uti: str, expected: str) -> None:
    assert image_format(uti) == expected


def _modified_at(world: World, asset_id: str) -> str:
    photo_id = reference_photo_id("ck", "smiths", asset_id)
    row = world.connection.execute(
        "SELECT modified_at FROM photos WHERE content_hash = ?", (photo_id,)
    ).fetchone()
    assert row is not None
    return str(row[0])


def test_taken_at_fallback(world: World) -> None:
    world.sync(
        FakeProvider(
            [
                listing(
                    asset("taken"),
                    asset("added", taken_at=None),
                    asset("seen", taken_at=None, added_at=None),
                )
            ]
        )
    )

    assert _modified_at(world, "taken").startswith("2020-05-01")
    assert _modified_at(world, "added").startswith("2021-06-02")
    assert _modified_at(world, "seen").startswith("2026-12-06")


def test_missing_dates_keep_stored(world: World) -> None:
    seed(world, "a1")

    world.sync(FakeProvider([listing(asset("a1", checksum="sum-2", taken_at=None, added_at=None))]))

    assert _modified_at(world, "a1").startswith("2020-05-01")


def test_repeated_asset_last_wins(world: World) -> None:
    result = world.sync(
        FakeProvider([listing(asset("a1", checksum="first"), asset("a1", checksum="last"))])
    )

    assert result.inserted == 1
    row = PhotoRepository(world.connection).reference_rows("smiths")[0]
    assert row.rendition_checksum == "last"


# Cache safety


def test_cache_symlinked_shard_is_not_followed(world: World, tmp_path: Path) -> None:
    seed(world, "a1", "a2", "a3")
    path = world.cache_file("a1")
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / path.name
    victim.write_bytes(b"keep")
    shard = path.parent
    path.unlink()
    shard.rmdir()
    shard.symlink_to(outside, target_is_directory=True)

    result = world.sync(FakeProvider([listing(asset("a1", checksum="sum-2"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.cache_files_deleted == 0
    assert victim.read_bytes() == b"keep"


def test_cache_delete_error_does_not_fail(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    seed(world, "a1")
    world.cache_file("a1")

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(Path, "unlink", refuse)
    with caplog.at_level(logging.WARNING, logger="frameflow.services.reference_sync"):
        result = world.sync(FakeProvider([listing(asset("a1", checksum="sum-2"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.cache_files_deleted == 0
    assert "PermissionError" in caplog.text


def test_missing_cache_file_is_fine(world: World) -> None:
    seed(world, "a1")

    result = world.sync(FakeProvider([listing(asset("a1", checksum="sum-2"))]))

    assert result.outcome is ReferenceSyncOutcome.APPLIED
    assert result.cache_files_deleted == 0


# RM5c rule: a dedicated connection


def test_locked_database_fails_then_retries(world: World) -> None:
    """The synchronizer works on its own connection; a busy writer makes the poll fail cleanly."""

    seed(world, "a1")
    sync_connection = open_existing(world.db_path, timeout=0.05)
    blocker = open_existing(world.db_path)
    try:
        synchronizer = ReferenceSynchronizer(sync_connection, world.cache, lambda: NOW)
        library = LibraryRepository(sync_connection).get("smiths")
        assert library is not None
        blocker.execute("BEGIN IMMEDIATE")

        locked = synchronizer.sync(library, FakeProvider([listing(asset("a2"))]))
        assert locked.outcome is ReferenceSyncOutcome.FAILED
        blocker.rollback()

        retried = synchronizer.sync(library, FakeProvider([listing(asset("a2"))]))
        assert retried.outcome is ReferenceSyncOutcome.APPLIED
        assert set(world.rows()) == {"a1", "a2"}
    finally:
        blocker.close()
        sync_connection.close()


def test_module_does_not_use_the_api_connection() -> None:
    source = Path(module.__file__).read_text()
    imports = {
        node.module or ""
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
    }

    assert not any(name.startswith("frameflow.api") for name in imports)
    assert "never the server's shared request" in (module.ReferenceSynchronizer.__doc__ or "")
