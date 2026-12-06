"""`frameflow admin library remove` end to end on a real database and cache (ADR-0014)."""

import base64
import sqlite3
from pathlib import Path

import pytest

from frameflow.cli.main import run
from frameflow.storage import initialize_database

pytestmark = pytest.mark.integration

KEY_B64 = base64.b64encode(b"KEYSYNTH" * 4).decode()
LINK = "https://photos.icloud.com/shared/album/LINKTOKENSYNTH0123456789abcd"
OTHER_LINK = "https://photos.icloud.com/shared/album/LINKTOKENSYNTHother012345678"


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "data" / "frameflow.db"
    generated = tmp_path / "data" / "generated"
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(db))
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(generated))
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", KEY_B64)
    initialize_database(db).close()
    return db, generated


def _add(monkeypatch: pytest.MonkeyPatch, slug: str, link: str) -> None:
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(link))
    assert run(["library", "add", slug, "--name", slug.title()]) == 0


def _seed(db: Path, library_id: str, prefix: str) -> None:
    connection = sqlite3.connect(db)
    for n in range(2):
        content_hash = f"{prefix}{n}"
        connection.execute(
            "INSERT INTO photos (library_id, source_path, content_hash, file_size, width,"
            " height, image_format, modified_at, provider_asset_id)"
            " VALUES (?, NULL, ?, 1, 1, 1, 'JPEG', '2026-12-06T00:00:00', ?)",
            (library_id, content_hash, content_hash),
        )
        connection.execute(
            "INSERT INTO photo_history (photo_id, client_name) VALUES (?, 'synthetic')",
            (content_hash,),
        )
    connection.execute(
        "INSERT INTO displays (display_id, library_id, token_sha256) VALUES (?, ?, ?)",
        (f"{library_id}-kitchen", library_id, f"{prefix}".ljust(64, "0")),
    )
    connection.commit()
    connection.close()


def _counts(db: Path, library_id: str) -> tuple[int, int, int, int]:
    connection = sqlite3.connect(db)
    try:
        photos = connection.execute(
            "SELECT COUNT(*) FROM photos WHERE library_id = ?", (library_id,)
        ).fetchone()[0]
        history = connection.execute(
            "SELECT COUNT(*) FROM photo_history WHERE photo_id IN"
            " (SELECT content_hash FROM photos WHERE library_id = ?)",
            (library_id,),
        ).fetchone()[0]
        displays = connection.execute(
            "SELECT COUNT(*) FROM displays WHERE library_id = ?", (library_id,)
        ).fetchone()[0]
        libraries = connection.execute(
            "SELECT COUNT(*) FROM libraries WHERE id = ?", (library_id,)
        ).fetchone()[0]
    finally:
        connection.close()
    return photos, history, displays, libraries


def _cache(generated: Path, recipe: str, slug: str) -> Path:
    directory = generated / "display" / recipe / slug
    directory.mkdir(parents=True)
    (directory / "photo.jpg").write_bytes(b"synthetic")
    return directory


def test_remove_deletes_rows_and_every_recipe_cache_but_nothing_else(
    paths: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, generated = paths
    _add(monkeypatch, "smiths", LINK)
    _add(monkeypatch, "joneses", OTHER_LINK)
    _seed(db, "smiths", "s")
    _seed(db, "joneses", "j")
    smiths_caches = [_cache(generated, r, "smiths") for r in ("old-recipe", "new-recipe")]
    joneses_cache = _cache(generated, "new-recipe", "joneses")
    default_cache = _cache(generated, "new-recipe", "default")
    capsys.readouterr()

    code = run(["library", "remove", "smiths", "--yes"])

    out = capsys.readouterr().out
    assert code == 0
    assert "2 photos, 2 history rows, 1 display, cache removed" in out
    assert _counts(db, "smiths") == (0, 0, 0, 0)
    assert _counts(db, "joneses") == (2, 2, 1, 1)
    assert all(not directory.exists() for directory in smiths_caches)
    assert (joneses_cache / "photo.jpg").exists()
    assert (default_cache / "photo.jpg").exists()


def test_failed_transaction_keeps_everything(
    paths: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db, generated = paths
    _add(monkeypatch, "smiths", LINK)
    _seed(db, "smiths", "s")
    cache = _cache(generated, "new-recipe", "smiths")
    connection = sqlite3.connect(db)
    connection.execute(
        "CREATE TRIGGER synthetic_failure BEFORE DELETE ON displays"
        " BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
    )
    connection.commit()
    connection.close()
    capsys.readouterr()

    code = run(["library", "remove", "smiths", "--yes"])

    err = capsys.readouterr().err
    assert code == 1
    assert "Traceback" not in err
    assert _counts(db, "smiths") == (2, 2, 1, 1)
    assert (cache / "photo.jpg").exists()
