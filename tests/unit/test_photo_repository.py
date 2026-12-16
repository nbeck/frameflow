import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from frameflow.domain import (
    DisplayEvent,
    Library,
    LocalSource,
    Photo,
    ReferenceSource,
    reference_photo_id,
)
from frameflow.history import RotationHistoryRepository
from frameflow.storage import (
    LibraryRepository,
    PhotoConflictError,
    PhotoRepository,
    ReferenceApplyOutcome,
    ReferenceApplyResult,
    ReferencePhotoValues,
    initialize_database,
)

pytestmark = pytest.mark.unit


def test_photo_repository_insert(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)

        repository.upsert(
            Photo(
                id="abc123",
                library_id="family",
                source=LocalSource(Path("/photos/family.jpg")),
                content_hash="abc123",
                file_size=12345,
                width=640,
                height=480,
                image_format="JPEG",
                modified_at=modified_at,
            )
        )

        assert repository.count() == 1
    finally:
        database.close()


def test_photo_repository_get_by_id_returns_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)
        photo = Photo(
            id="abc123",
            library_id="family",
            source=LocalSource(Path("/photos/family.jpg")),
            content_hash="abc123",
            file_size=12345,
            width=640,
            height=480,
            image_format="JPEG",
            modified_at=modified_at,
        )
        repository.upsert(photo)

        # Photo.id == content_hash in the current filesystem implementation
        result = repository.get_by_id("family", "abc123")

        assert result is not None
        assert result.id == "abc123"
        assert result.source_path == Path("/photos/family.jpg")
    finally:
        database.close()


def test_photo_repository_get_by_id_returns_none_for_unknown_id(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)

        assert repository.get_by_id("family", "does-not-exist") is None
    finally:
        database.close()


def test_photo_repository_upsert(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    modified_at = datetime(2026, 1, 1, tzinfo=UTC)

    try:
        repository = PhotoRepository(database)

        photo = Photo(
            id="abc123",
            library_id="family",
            source=LocalSource(Path("/photos/family.jpg")),
            content_hash="abc123",
            file_size=12345,
            width=640,
            height=480,
            image_format="JPEG",
            modified_at=modified_at,
        )

        repository.upsert(photo)
        repository.upsert(photo)

        assert repository.count() == 1
    finally:
        database.close()


def _make_photo(n: int) -> Photo:
    return Photo(
        id=f"hash-{n}",
        library_id="family",
        source=LocalSource(Path(f"/photos/photo-{n}.jpg")),
        content_hash=f"hash-{n}",
        file_size=100,
        width=100,
        height=100,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_list_all_excludes_unavailable_photos(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        repository.upsert(_make_photo(1))
        repository.upsert(_make_photo(2))

        repository.mark_unavailable("family", {Path("/photos/photo-1.jpg")})

        photos = repository.list_all("family")

        assert len(photos) == 1
        assert photos[0].id == "hash-2"
    finally:
        database.close()


def test_upsert_restores_available_flag(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        photo = _make_photo(1)
        repository.upsert(photo)
        assert photo.source_path is not None
        repository.mark_unavailable("family", {photo.source_path})

        assert repository.list_all("family") == []

        repository.upsert(photo)

        assert len(repository.list_all("family")) == 1
    finally:
        database.close()


def test_mark_unavailable_returns_actual_rows_updated(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        repository.upsert(_make_photo(1))
        repository.upsert(_make_photo(2))

        count = repository.mark_unavailable(
            "family",
            {
                Path("/photos/photo-1.jpg"),
                Path("/photos/photo-2.jpg"),
                Path("/photos/does-not-exist.jpg"),
            },
        )

        assert count == 2
    finally:
        database.close()


def test_mark_unavailable_skips_rows_already_unavailable(tmp_path: Path) -> None:
    """#168: a second call for the same missing path changes nothing."""

    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)
        repository.upsert(_make_photo(1))
        database.execute("UPDATE photos SET updated_at = '2000-01-01 00:00:00'")
        database.commit()
        path = {Path("/photos/photo-1.jpg")}
        assert repository.mark_unavailable("family", path) == 1
        database.execute("UPDATE photos SET updated_at = '2000-01-01 00:00:00'")
        database.commit()

        assert repository.mark_unavailable("family", path) == 0
        assert database.execute("SELECT updated_at FROM photos").fetchone() == (
            "2000-01-01 00:00:00",
        )
    finally:
        database.close()


def test_mark_unavailable_empty_set_returns_zero(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")

    try:
        repository = PhotoRepository(database)

        assert repository.mark_unavailable("family", set()) == 0
    finally:
        database.close()


def _photo(content_hash: str, path: str) -> Photo:
    return Photo(
        id=content_hash,
        library_id="family",
        source=LocalSource(Path(path)),
        content_hash=content_hash,
        file_size=100,
        width=640,
        height=480,
        image_format="JPEG",
        modified_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_upsert_moves_existing_photo_to_new_path_with_same_hash(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("abc123", "/photos/old.jpg"))
        repository.mark_unavailable("family", {Path("/photos/old.jpg")})
        (row_id,) = database.execute("SELECT id FROM photos").fetchone()

        repository.upsert(_photo("abc123", "/photos/2026/new.jpg"))

        assert repository.count() == 1
        assert database.execute("SELECT id FROM photos").fetchone() == (row_id,)
        assert repository.list_paths("family") == {Path("/photos/2026/new.jpg")}
        moved = repository.get_by_id("family", "abc123")
        assert moved is not None
        assert moved.source_path == Path("/photos/2026/new.jpg")
        assert [p.id for p in repository.list_all("family")] == ["abc123"]
    finally:
        database.close()


def test_upsert_conflict_raises_photo_conflict_error_and_keeps_connection_usable(
    tmp_path: Path,
) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("hash-a", "/photos/a.jpg"))
        # A path is always freed before the write (ADR-0012), so force a constraint failure.
        database.execute("""
            CREATE TRIGGER reject_b BEFORE INSERT ON photos
            WHEN NEW.source_path = '/photos/b.jpg'
            BEGIN SELECT RAISE(ABORT, 'rejected'); END
            """)

        with pytest.raises(PhotoConflictError) as excinfo:
            repository.upsert(_photo("hash-b", "/photos/b.jpg"))

        assert excinfo.value.source_path == Path("/photos/b.jpg")
        assert isinstance(excinfo.value.__cause__, sqlite3.IntegrityError)
        assert repository.list_paths("family") == {Path("/photos/a.jpg")}

        repository.upsert(_photo("hash-c", "/photos/c.jpg"))
        assert repository.count() == 2
    finally:
        database.close()


def _display(database: sqlite3.Connection, photo_id: str) -> None:
    RotationHistoryRepository(database).record(
        "family",
        DisplayEvent(photo_id=photo_id, client_id="kitchen", displayed_at=datetime.now(UTC)),
    )


def _rows(database: sqlite3.Connection) -> list[tuple[str | None, str, int]]:
    return database.execute(
        "SELECT source_path, content_hash, available FROM photos ORDER BY content_hash"
    ).fetchall()


def test_new_content_at_displayed_path_detaches_old_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        _display(database, "old")

        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert _rows(database) == [("/photos/a.jpg", "new", 1), (None, "old", 0)]
        assert [p.id for p in repository.list_all("family")] == ["new"]
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()


def test_new_content_at_undisplayed_path_deletes_old_photo(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        repository.mark_unavailable("family", {Path("/photos/a.jpg")})

        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert _rows(database) == [("/photos/a.jpg", "new", 1)]
    finally:
        database.close()


def test_detached_photo_is_reattached_when_its_content_returns(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        (row_id,) = database.execute("SELECT id FROM photos").fetchone()
        _display(database, "old")
        repository.upsert(_photo("new", "/photos/a.jpg"))

        repository.upsert(_photo("old", "/photos/a.jpg"))  # the edit is reverted

        # "new" was never displayed, so it is deleted; "old" is back on its own row.
        assert _rows(database) == [("/photos/a.jpg", "old", 1)]
        assert database.execute("SELECT id FROM photos WHERE content_hash = 'old'").fetchone() == (
            row_id,
        )
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()


def test_detached_photos_are_hidden_from_path_and_id_lookups(tmp_path: Path) -> None:
    database = initialize_database(tmp_path / "frameflow.db")
    try:
        repository = PhotoRepository(database)
        repository.upsert(_photo("old", "/photos/a.jpg"))
        _display(database, "old")
        repository.upsert(_photo("new", "/photos/a.jpg"))

        assert repository.list_paths("family") == {Path("/photos/a.jpg")}
        assert repository.get_by_id("family", "old") is None
        assert repository.get_by_id("family", "new") is not None

        assert repository.delete_missing(set()) == 1
        assert _rows(database) == [(None, "old", 0)]
        assert database.execute("SELECT photo_id FROM photo_history").fetchall() == [("old",)]
    finally:
        database.close()


# Reference rows (ADR-0013): apply_reference_changes and reference_rows.

_LINK = "AQ==synthetic-ciphertext"
_SYNCED_AT = datetime(2026, 12, 6, 12, 0, 0, tzinfo=UTC)


def _reference_db(tmp_path: Path, *library_ids: str) -> sqlite3.Connection:
    database = initialize_database(tmp_path / "frameflow.db")
    for library_id in library_ids or ("smiths",):
        LibraryRepository(database).add(
            Library(id=library_id, name=library_id, provider="ck", link_token_enc=_LINK)
        )
    return database


def _values(
    asset: str,
    checksum: str = "sum-1",
    tag: str = "tag-1",
    modified_at: datetime | None = None,
) -> ReferencePhotoValues:
    return ReferencePhotoValues(
        provider_asset_id=asset,
        file_size=1000,
        width=4032,
        height=3024,
        image_format="JPEG",
        modified_at=modified_at,
        rendition_checksum=checksum,
        change_tag=tag,
    )


def _apply(
    database: sqlite3.Connection,
    present: list[ReferencePhotoValues],
    removed: set[str] | None = None,
    library_id: str = "smiths",
    link: str | None = _LINK,
) -> ReferenceApplyResult:
    return PhotoRepository(database).apply_reference_changes(
        library_id, link, present, removed or set(), '{"token": "synthetic"}', _SYNCED_AT
    )


def _ref_display(database: sqlite3.Connection, photo_id: str) -> None:
    RotationHistoryRepository(database).record(
        "smiths",
        DisplayEvent(photo_id=photo_id, client_id="kitchen", displayed_at=datetime.now(UTC)),
    )


def test_apply_inserts_new_reference_rows(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    taken = datetime(2025, 7, 4, 9, 30, tzinfo=UTC)
    try:
        result = _apply(database, [_values("A/1+x", modified_at=taken), _values("B/2")])

        assert result.outcome is ReferenceApplyOutcome.APPLIED
        assert (result.inserted, result.updated, result.stale_photo_ids) == (2, 0, ())
        rows = PhotoRepository(database).reference_rows("smiths")
        assert {row.photo_id for row in rows} == {
            reference_photo_id("ck", "smiths", "A/1+x"),
            reference_photo_id("ck", "smiths", "B/2"),
        }
        assert all(row.available and not row.has_history for row in rows)
        photo = PhotoRepository(database).get_by_id(
            "smiths", reference_photo_id("ck", "smiths", "A/1+x")
        )
        assert photo is not None
        assert photo.source == ReferenceSource("ck", "A/1+x")
        assert photo.content_hash == photo.id
        assert (photo.width, photo.height, photo.file_size) == (4032, 3024, 1000)
        assert photo.modified_at == taken
        library = LibraryRepository(database).get("smiths")
        assert library is not None
        assert library.last_synced_at == _SYNCED_AT
        assert library.provider_state == '{"token": "synthetic"}'
    finally:
        database.close()


def test_apply_uses_synced_at_when_photo_date_is_missing(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        _apply(database, [_values("A")])
        photo = PhotoRepository(database).get_by_id(
            "smiths", reference_photo_id("ck", "smiths", "A")
        )
        assert photo is not None
        assert photo.modified_at == _SYNCED_AT
    finally:
        database.close()


def test_apply_update_keeps_date_and_flags_changed_renditions(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    taken = datetime(2025, 7, 4, tzinfo=UTC)
    try:
        _apply(database, [_values("A", modified_at=taken), _values("B"), _values("C")])

        result = _apply(
            database, [_values("A"), _values("B", checksum="sum-2"), _values("C", tag="tag-2")]
        )

        assert (result.inserted, result.updated) == (0, 2)  # A is unchanged
        assert set(result.stale_photo_ids) == {
            reference_photo_id("ck", "smiths", "B"),
            reference_photo_id("ck", "smiths", "C"),
        }
        photo = PhotoRepository(database).get_by_id(
            "smiths", reference_photo_id("ck", "smiths", "A")
        )
        assert photo is not None
        assert photo.modified_at == taken  # a missing date keeps the stored one
        by_asset = {
            row.provider_asset_id: row for row in PhotoRepository(database).reference_rows("smiths")
        }
        assert (by_asset["B"].rendition_checksum, by_asset["C"].change_tag) == ("sum-2", "tag-2")
    finally:
        database.close()


def _updated_at(database: sqlite3.Connection, asset: str) -> str:
    row = database.execute(
        "SELECT updated_at FROM photos WHERE provider_asset_id = ?", (asset,)
    ).fetchone()
    return str(row[0])


def test_apply_unchanged_resync_updates_nothing(tmp_path: Path) -> None:
    """#167: an unchanged listing counts 0 updated and writes no row."""

    database = _reference_db(tmp_path)
    taken = datetime(2025, 7, 4, tzinfo=UTC)
    try:
        _apply(database, [_values("A", modified_at=taken), _values("B")])
        database.execute("UPDATE photos SET updated_at = '2000-01-01 00:00:00'")
        database.commit()

        # B's missing date keeps the stored one, so it is unchanged too.
        result = _apply(database, [_values("A", modified_at=taken), _values("B")])

        assert (result.inserted, result.updated, result.reappeared) == (0, 0, 0)
        assert result.stale_photo_ids == ()
        assert {_updated_at(database, a) for a in ("A", "B")} == {"2000-01-01 00:00:00"}
    finally:
        database.close()


def test_apply_changed_checksum_counts_one_updated(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        _apply(database, [_values("A"), _values("B")])

        result = _apply(database, [_values("A", checksum="sum-2"), _values("B")])

        assert (result.inserted, result.updated, result.reappeared) == (0, 1, 0)
        assert result.stale_photo_ids == (reference_photo_id("ck", "smiths", "A"),)
    finally:
        database.close()


def test_apply_changed_size_counts_updated_but_not_stale(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        _apply(database, [_values("A")])
        resized = ReferencePhotoValues(
            provider_asset_id="A",
            file_size=2000,
            width=4032,
            height=3024,
            image_format="JPEG",
            modified_at=None,
            rendition_checksum="sum-1",
            change_tag="tag-1",
        )

        result = _apply(database, [resized])

        assert (result.updated, result.stale_photo_ids) == (1, ())
        assert database.execute("SELECT file_size FROM photos").fetchone() == (2000,)
    finally:
        database.close()


def test_apply_reappeared_counts_back_not_updated(tmp_path: Path) -> None:
    """#167: a photo that comes back is 1 back and 0 updated, even if it also changed."""

    database = _reference_db(tmp_path)
    photo_id = reference_photo_id("ck", "smiths", "A")
    try:
        _apply(database, [_values("A")])
        _ref_display(database, photo_id)
        _apply(database, [], {"A"})

        result = _apply(database, [_values("A", checksum="sum-2")])

        assert (result.reappeared, result.updated, result.inserted) == (1, 0, 0)
        [row] = PhotoRepository(database).reference_rows("smiths")
        assert row.available and row.rendition_checksum == "sum-2"
    finally:
        database.close()


def test_reads_carry_the_stored_rendition_checksum(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        _apply(database, [_values("A", checksum="sum-9")])
        repository = PhotoRepository(database)
        photo_id = reference_photo_id("ck", "smiths", "A")

        fetched = repository.get_by_id("smiths", photo_id)
        (listed,) = repository.list_all("smiths")

        for photo in (fetched, listed):
            assert photo is not None
            assert isinstance(photo.source, ReferenceSource)
            assert photo.source.rendition_checksum == "sum-9"
            # Not identity: the checksum changes without the photo changing.
            assert photo.source == ReferenceSource("ck", "A")
            assert "sum-9" not in repr(photo.source)
    finally:
        database.close()


def test_apply_removes_rows_by_history(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    shown = reference_photo_id("ck", "smiths", "shown")
    unseen = reference_photo_id("ck", "smiths", "unseen")
    try:
        _apply(database, [_values("shown"), _values("unseen"), _values("kept")])
        _ref_display(database, shown)

        result = _apply(database, [_values("kept")], {"shown", "unseen", "never-stored"})

        assert (result.removed_kept, result.removed_deleted) == (1, 1)
        assert set(result.stale_photo_ids) == {shown, unseen}
        by_id = {row.photo_id: row for row in PhotoRepository(database).reference_rows("smiths")}
        assert unseen not in by_id
        assert not by_id[shown].available and by_id[shown].has_history
        assert PhotoRepository(database).get_by_id("smiths", shown) is None
        assert database.execute(
            "SELECT COUNT(*) FROM photo_history WHERE photo_id = ?", (shown,)
        ).fetchone() == (1,)

        again = _apply(database, [_values("kept")], {"shown"})
        assert (again.removed_kept, again.removed_deleted, again.stale_photo_ids) == (0, 0, ())
    finally:
        database.close()


def test_apply_ignores_removal_of_an_asset_that_is_also_present(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        _apply(database, [_values("A")])

        result = _apply(database, [_values("A")], {"A"})

        assert (result.updated, result.removed_kept, result.removed_deleted) == (0, 0, 0)
        assert [row.available for row in PhotoRepository(database).reference_rows("smiths")] == [
            True
        ]
    finally:
        database.close()


def test_apply_reappearing_asset_keeps_its_history(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    photo_id = reference_photo_id("ck", "smiths", "A")
    try:
        _apply(database, [_values("A")])
        _ref_display(database, photo_id)
        _apply(database, [], {"A"})

        result = _apply(database, [_values("A")])

        assert (result.reappeared, result.updated, result.inserted) == (1, 0, 0)
        [row] = PhotoRepository(database).reference_rows("smiths")
        assert row.photo_id == photo_id and row.available and row.has_history
    finally:
        database.close()


def test_apply_clears_status_and_accepted_anomaly(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    libraries = LibraryRepository(database)
    try:
        libraries.set_status("smiths", "throttled", "anomaly", _SYNCED_AT)
        assert libraries.accept_sync("smiths")

        _apply(database, [_values("A")])

        library = libraries.get("smiths")
        assert library is not None
        assert (library.status, library.status_detail, library.throttled_until) == (
            "ok",
            None,
            None,
        )
    finally:
        database.close()


@pytest.mark.parametrize(
    ("library_id", "link", "outcome"),
    [
        ("gone", _LINK, ReferenceApplyOutcome.LIBRARY_GONE),
        ("default", None, ReferenceApplyOutcome.LIBRARY_GONE),
        ("smiths", "AQ==older-ciphertext", ReferenceApplyOutcome.LINK_CHANGED),
    ],
)
def test_apply_writes_nothing_when_library_changed(
    tmp_path: Path, library_id: str, link: str | None, outcome: ReferenceApplyOutcome
) -> None:
    database = _reference_db(tmp_path)
    try:
        result = _apply(database, [_values("A")], library_id=library_id, link=link)

        assert result == ReferenceApplyResult(outcome)
        assert database.execute(
            "SELECT COUNT(*) FROM photos WHERE provider_asset_id IS NOT NULL"
        ).fetchone() == (0,)
        library = LibraryRepository(database).get("smiths")
        assert library is not None
        assert library.last_synced_at is None
    finally:
        database.close()


def test_same_asset_in_two_libraries_is_two_photos(tmp_path: Path) -> None:
    database = _reference_db(tmp_path, "smiths", "joneses")
    try:
        _apply(database, [_values("A")], library_id="smiths")
        _apply(database, [_values("A")], library_id="joneses")

        [smiths] = PhotoRepository(database).reference_rows("smiths")
        [joneses] = PhotoRepository(database).reference_rows("joneses")
        assert smiths.photo_id != joneses.photo_id
    finally:
        database.close()


def test_reference_rows_coexist_with_local_rows(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    try:
        PhotoRepository(database).upsert(_photo("a" * 64, "/photos/local.jpg"))
        _apply(database, [_values("A")])

        assert PhotoRepository(database).reference_rows("family") == []
        assert len(PhotoRepository(database).reference_rows("smiths")) == 1
        assert PhotoRepository(database).count() == 2
    finally:
        database.close()


def test_apply_rolls_back_on_integrity_error(tmp_path: Path) -> None:
    database = _reference_db(tmp_path)
    clash = reference_photo_id("ck", "smiths", "B")
    try:
        # A local row that already holds the content_hash the new reference row needs.
        PhotoRepository(database).upsert(_photo(clash, "/photos/clash.jpg"))

        with pytest.raises(sqlite3.IntegrityError):
            _apply(database, [_values("A"), _values("B")])

        assert PhotoRepository(database).reference_rows("smiths") == []
        library = LibraryRepository(database).get("smiths")
        assert library is not None
        assert library.last_synced_at is None
        assert not database.in_transaction
    finally:
        database.close()
