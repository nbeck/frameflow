"""`frameflow admin key rotate` (ADR-0014, RM7c). Synthetic links and keys only; no network."""

import base64
import io
import logging
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from frameflow.cli.main import run
from frameflow.domain import Library
from frameflow.security import KeyRing, LinkCipher
from frameflow.storage import LibraryRepository, initialize_database, open_existing

pytestmark = pytest.mark.unit

OLD_KEY = b"OLDKEYSY" * 4
NEW_KEY = b"NEWKEYSY" * 4
OLD_B64 = base64.b64encode(OLD_KEY).decode()
NEW_B64 = base64.b64encode(NEW_KEY).decode()
TOKENS = {
    "smiths": "TOKENSYNTHONE0123456789abc",
    "joneses": "TOKENSYNTHTWO0123456789abc",
    "lees": "TOKENSYNTHTHREE012345678abc",
}
PROVIDERS = {"smiths": "ck", "joneses": "ck", "lees": "ss"}  # one legacy shared album row
SS_STATE = '{"partition_host": "p42-sharedstreams.icloud.com", "sync_token": "SYNTH-CTAG-0001"}'
SECRET_MARKERS = (OLD_B64, NEW_B64, "OLDKEYSY", "NEWKEYSY", "TOKENSYNTH")


class FakeStdin(io.StringIO):
    def __init__(self, tty: bool) -> None:
        super().__init__("")
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


@dataclass
class Result:
    code: int
    out: str
    err: str

    @property
    def text(self) -> str:
        return self.out + self.err


Cli = Callable[..., Result]


@dataclass
class Env:
    db: Path


def _seed(db: Path, version: int = 1, tokens: dict[str, str] = TOKENS) -> None:
    connection = initialize_database(db)
    repository = LibraryRepository(connection)
    cipher = LinkCipher(OLD_KEY, version)
    for slug, token in tokens.items():
        repository.add_reference(
            Library(
                id=slug,
                name=slug,
                provider=PROVIDERS.get(slug, "ck"),
                link_token_enc=cipher.encrypt(slug, token),
            ),
            limit=10,
        )
    connection.execute("UPDATE libraries SET provider_state = ? WHERE provider = 'ss'", (SS_STATE,))
    connection.commit()
    connection.close()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "data" / "frameflow.db"
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(db))
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(tmp_path / "data" / "generated"))
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", OLD_B64)
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY_NEW", NEW_B64)
    _seed(db)
    return Env(db=db)


@pytest.fixture
def cli(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Iterator[Cli]:
    def invoke(*argv: str, tty: bool = False) -> Result:
        monkeypatch.setattr("sys.stdin", FakeStdin(tty))
        code = run(list(argv))
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err)

    yield invoke


def _blobs(db: Path) -> dict[str, str]:
    connection = open_existing(db)
    try:
        return {
            str(row[0]): str(row[1])
            for row in connection.execute(
                "SELECT id, link_token_enc FROM libraries WHERE id != 'default'"
            )
        }
    finally:
        connection.close()


def _assert_clean(text: str) -> None:
    for marker in SECRET_MARKERS:
        assert marker not in text


def test_rotation_reencrypts_every_library_under_the_new_key(cli: Cli, env: Env) -> None:
    result = cli("key", "rotate")

    assert result.code == 0, result.err
    assert "rotated 3 links from key version 1 to 2" in result.out
    ring = KeyRing({2: NEW_KEY})
    for slug, blob in _blobs(env.db).items():
        assert ring.decrypt(slug, blob) == TOKENS[slug]
        with pytest.raises(Exception, match="key version 2"):
            LinkCipher(OLD_KEY).decrypt(slug, blob)  # the old key is no longer needed
    _assert_clean(result.text)


def test_rotation_keeps_each_provider_and_its_state(cli: Cli, env: Env) -> None:
    def rows() -> list[tuple[str, str, str | None]]:
        connection = open_existing(env.db)
        try:
            return [
                (str(row[0]), str(row[1]), row[2])
                for row in connection.execute(
                    "SELECT id, provider, provider_state FROM libraries ORDER BY id"
                )
            ]
        finally:
            connection.close()

    before = rows()

    assert cli("key", "rotate").code == 0

    assert rows() == before
    assert ("lees", "ss", SS_STATE) in before


def test_server_cipher_reads_rotated_links_with_only_the_new_key(cli: Cli, env: Env) -> None:
    from pydantic import SecretStr

    from frameflow.security.link_crypto import cipher_from_key

    cli("key", "rotate")

    server = cipher_from_key(SecretStr(NEW_B64))
    for slug, blob in _blobs(env.db).items():
        assert server.decrypt(slug, blob) == TOKENS[slug]


def test_new_links_after_rotation_use_the_current_version(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli("key", "rotate")
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", NEW_B64)
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY_NEW")
    link = "https://photos.icloud.com/shared/album/TOKENSYNTHFOUR012345678abc"
    monkeypatch.setattr("sys.stdin", io.StringIO(link + "\n"))
    assert run(["library", "add", "parks", "--name", "Parks"]) == 0

    blob = _blobs(env.db)["parks"]
    assert base64.b64decode(blob)[0] == 2


def test_one_bad_link_leaves_every_row_unchanged(cli: Cli, env: Env) -> None:
    connection = sqlite3.connect(env.db)
    bad = LinkCipher(b"OTHERKEY" * 4).encrypt("lees", TOKENS["lees"])
    connection.execute("UPDATE libraries SET link_token_enc = ? WHERE id = 'lees'", (bad,))
    connection.commit()
    connection.close()
    before = _blobs(env.db)

    result = cli("key", "rotate")

    assert result.code == 1
    assert "nothing was written" in result.err
    assert _blobs(env.db) == before
    assert not list(env.db.parent.glob("*.keyrot-*.bak"))
    _assert_clean(result.text)


def test_a_write_failure_rolls_back_every_row(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _blobs(env.db)
    real = LibraryRepository.replace_links

    def racing(self: LibraryRepository, changes: dict[str, tuple[str, str]]) -> None:
        # Another writer changed the last row after it was read.
        last = list(changes)[-1]
        other = sqlite3.connect(env.db)
        other.execute("UPDATE libraries SET link_token_enc = 'x' WHERE id = ?", (last,))
        other.commit()
        other.close()
        real(self, changes)

    monkeypatch.setattr(LibraryRepository, "replace_links", racing)

    result = cli("key", "rotate")

    assert result.code == 1
    assert "nothing was written" in result.err
    after = _blobs(env.db)
    changed = [slug for slug in before if after[slug] != before[slug]]
    assert len(changed) == 1 and after[changed[0]] == "x"


def test_wrong_old_key_aborts(cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", base64.b64encode(b"WRONGKEY" * 4).decode())
    before = _blobs(env.db)

    result = cli("key", "rotate")

    assert result.code == 1
    assert _blobs(env.db) == before
    assert not list(env.db.parent.glob("*.keyrot-*.bak"))
    _assert_clean(result.text)


def test_mixed_versions_are_refused(cli: Cli, env: Env) -> None:
    connection = sqlite3.connect(env.db)
    blob = LinkCipher(OLD_KEY, 2).encrypt("lees", TOKENS["lees"])
    connection.execute("UPDATE libraries SET link_token_enc = ? WHERE id = 'lees'", (blob,))
    connection.commit()
    connection.close()
    before = _blobs(env.db)

    result = cli("key", "rotate")

    assert result.code == 1
    assert "mixed key versions (1, 2)" in result.err
    assert _blobs(env.db) == before


def test_dry_run_writes_nothing(cli: Cli, env: Env) -> None:
    before = _blobs(env.db)

    result = cli("key", "rotate", "--dry-run")

    assert result.code == 0
    assert (
        "dry run: 3 links would be rotated from key version 1 to 2; nothing written" in result.out
    )
    assert _blobs(env.db) == before
    assert not list(env.db.parent.glob("*.keyrot-*.bak"))
    _assert_clean(result.text)


def test_backup_is_written_before_the_change_and_a_second_rotation_keeps_it(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _blobs(env.db)

    assert cli("key", "rotate").code == 0

    backup = Path(f"{env.db}.keyrot-v1.bak")
    assert backup.is_file()
    assert _blobs(backup) == before

    # Rotate again (version 2 -> 3): it gets its own backup, the first is untouched.
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", NEW_B64)
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY_NEW", base64.b64encode(b"THIRDKEY" * 4).decode())
    assert cli("key", "rotate").code == 0
    assert Path(f"{env.db}.keyrot-v2.bak").is_file()
    assert _blobs(backup) == before


def test_existing_backup_is_refused_and_untouched(cli: Cli, env: Env) -> None:
    backup = Path(f"{env.db}.keyrot-v1.bak")
    backup.write_bytes(b"precious")
    before = _blobs(env.db)

    result = cli("key", "rotate")

    assert result.code == 1
    assert "backup already exists" in result.err
    assert backup.read_bytes() == b"precious"
    assert _blobs(env.db) == before


def test_a_key_in_argv_is_rejected_and_not_echoed(cli: Cli, env: Env) -> None:
    for argv in (
        ("key", "rotate", NEW_B64),
        ("key", "rotate", "--new-key", NEW_B64),
        ("key", "rotate", f"--new-key={NEW_B64}"),
    ):
        result = cli(*argv)
        assert result.code == 2
        _assert_clean(result.text)
    assert not list(env.db.parent.glob("*.keyrot-*.bak"))


def test_prompt_is_used_when_the_env_var_is_absent(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY_NEW")
    asked: list[str] = []

    def fake_getpass(prompt: str = "") -> str:
        asked.append(prompt)
        return NEW_B64

    monkeypatch.setattr("getpass.getpass", fake_getpass)

    result = cli("key", "rotate", tty=True)

    assert result.code == 0, result.err
    assert asked == ["New link key: "]
    _assert_clean(result.text)


def test_no_terminal_and_no_env_var_is_a_usage_error(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY_NEW")

    result = cli("key", "rotate")

    assert result.code == 2
    assert "FRAMEFLOW_LINK_KEY_NEW" in result.err
    _assert_clean(result.text)


@pytest.mark.parametrize("bad", ["not-base64!", base64.b64encode(b"short").decode(), OLD_B64])
def test_bad_or_same_new_key_is_refused(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch, bad: str
) -> None:
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY_NEW", bad)
    before = _blobs(env.db)

    result = cli("key", "rotate")

    assert result.code == 2
    assert _blobs(env.db) == before
    assert "not-base64" not in result.text


def test_nothing_to_rotate(
    cli: Cli, env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty" / "frameflow.db"
    initialize_database(empty).close()
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(empty))

    result = cli("key", "rotate")

    assert result.code == 0
    assert "nothing to rotate" in result.out


def test_no_secret_reaches_logs(cli: Cli, env: Env, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        cli("key", "rotate", "--dry-run")
        cli("key", "rotate")

    _assert_clean(caplog.text)


def test_keyring_decrypts_any_known_version_and_encrypts_with_the_newest() -> None:
    ring = KeyRing({1: OLD_KEY, 2: NEW_KEY})
    old_blob = LinkCipher(OLD_KEY, 1).encrypt("smiths", "TOKENSYNTHONE0123456789abc")

    assert ring.decrypt("smiths", old_blob) == "TOKENSYNTHONE0123456789abc"
    new_blob = ring.encrypt("smiths", "TOKENSYNTHONE0123456789abc")
    assert base64.b64decode(new_blob)[0] == 2
    assert LinkCipher(NEW_KEY, 2).decrypt("smiths", new_blob) == "TOKENSYNTHONE0123456789abc"
    assert repr(ring) == "KeyRing(versions=[1, 2])"
    assert NEW_B64 not in repr(ring)
