"""Tests never open the default database in data/ (#166, #124)."""

from pathlib import Path

import pytest

from frameflow.api.dependencies import get_database_connection
from frameflow.config import Settings, load_settings


@pytest.mark.unit
def test_default_database_path_is_under_tmp_path(tmp_path: Path) -> None:
    assert Path(load_settings().database_path) == tmp_path / "default.db"
    # Settings built directly in a test read the environment too.
    assert Path(Settings(photo_library="/fake/photos").database_path) == tmp_path / "default.db"


@pytest.mark.unit
def test_shared_connection_opens_the_tmp_path_database(tmp_path: Path) -> None:
    connection = get_database_connection()

    assert (
        Path(connection.execute("PRAGMA database_list").fetchone()[2])
        == (tmp_path / "default.db").resolve()
    )
