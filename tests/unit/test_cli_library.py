"""`frameflow admin library …` (ADR-0014). Synthetic links and key only; no network."""

import base64
import builtins
import getpass
import io
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr

from frameflow.cli.main import run
from frameflow.security import LinkCipher
from frameflow.storage import LibraryRepository, initialize_database, open_existing

pytestmark = pytest.mark.unit

KEY = b"KEYSYNTH" * 4
KEY_B64 = base64.b64encode(KEY).decode()
TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
LINK = f"https://photos.icloud.com/shared/album/{TOKEN}"
NEW_TOKEN = "LINKTOKENSYNTHnew0123456789"  # noqa: S105 - synthetic
NEW_LINK = f"https://photos.icloud.com/shared/album/{NEW_TOKEN}"
# A legacy shared album link: the token is the whole fragment, long, with an underscore.
SS_TOKEN = "B0" + "LINKTOKENSYNTH" * 4 + "_" + "LINKTOKENSYNTH"
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
NEW_SS_TOKEN = "A1" + "LINKTOKENSYNTH" * 3 + "_new"
NEW_SS_LINK = f"https://icloud.com/sharedalbum/#{NEW_SS_TOKEN}"
LEGACY_MESSAGE = (
    "This looks like an older iCloud shared album link, but the album code after # is missing "
    "or not valid. Copy the full link again."
)
SECRET_MARKERS = ("LINKTOKENSYNTH", KEY_B64, "KEYSYNTH")


class FakeStdin(io.StringIO):
    """stdin with a chosen isatty(); `read_count` shows whether a command read it."""

    def __init__(self, text: str = "", tty: bool = False) -> None:
        super().__init__(text)
        self._tty = tty
        self.read_count = 0

    def isatty(self) -> bool:
        return self._tty

    def read(self, size: int | None = -1, /) -> str:
        self.read_count += 1
        return super().read(size)


@dataclass
class Result:
    code: int
    out: str
    err: str
    stdin: FakeStdin

    @property
    def text(self) -> str:
        return self.out + self.err


Cli = Callable[..., Result]


@dataclass
class Env:
    db: Path
    generated: Path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.chdir(tmp_path)  # no real .env is read
    db = tmp_path / "data" / "frameflow.db"
    generated = tmp_path / "data" / "generated"
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(db))
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(generated))
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", KEY_B64)
    monkeypatch.delenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", raising=False)
    initialize_database(db).close()
    return Env(db=db, generated=generated)


@pytest.fixture
def cli(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Cli]:
    def invoke(*argv: str, stdin: str = "", tty: bool = False) -> Result:
        fake = FakeStdin(stdin, tty)
        monkeypatch.setattr("sys.stdin", fake)
        code = run(list(argv))
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err, fake)

    yield invoke


def _repository(env: Env) -> tuple[sqlite3.Connection, LibraryRepository]:
    connection = open_existing(env.db)
    return connection, LibraryRepository(connection)


def _stored_blob(env: Env, slug: str) -> str | None:
    connection, repository = _repository(env)
    try:
        library = repository.get(slug)
        return None if library is None else library.link_token_enc
    finally:
        connection.close()


def _add_smiths(cli: Cli) -> None:
    result = cli("library", "add", "smiths", "--name", "Smith Family", stdin=LINK + "\n")
    assert result.code == 0, result.err


def _assert_no_secrets(text: str) -> None:
    for marker in SECRET_MARKERS:
        assert marker not in text


# add


def test_add_stores_encrypted_bare_token(cli: Cli, env: Env) -> None:
    result = cli("library", "add", "smiths", "--name", "Smith Family", stdin=LINK + "\n")

    assert result.code == 0
    assert result.out == "added library smiths (ck): link: set, last synced never, status ok\n"
    assert result.err == ""
    blob = _stored_blob(env, "smiths")
    assert blob is not None
    assert LinkCipher(KEY).decrypt("smiths", blob) == TOKEN
    _assert_no_secrets(result.text)


@pytest.mark.parametrize("link", [SS_LINK, SS_LINK.replace("/#", "#"), f"  {SS_LINK}\n"])
def test_add_legacy_link_stores_provider_ss(cli: Cli, env: Env, link: str) -> None:
    result = cli("library", "add", "streams", "--name", "Streams", stdin=link)

    assert result.code == 0, result.err
    assert result.out == "added library streams (ss): link: set, last synced never, status ok\n"
    assert result.err == ""
    connection, repository = _repository(env)
    try:
        library = repository.get("streams")
    finally:
        connection.close()
    assert library is not None
    assert library.provider == "ss"
    assert library.link_token_enc is not None
    assert SS_TOKEN not in library.link_token_enc
    assert LinkCipher(KEY).decrypt("streams", library.link_token_enc) == SS_TOKEN
    _assert_no_secrets(result.text)


def test_add_reads_a_hidden_prompt_on_a_terminal(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts: list[str] = []

    def fake_getpass(prompt: str = "") -> str:
        prompts.append(prompt)
        return LINK

    monkeypatch.setattr(getpass, "getpass", fake_getpass)

    result = cli("library", "add", "smiths", "--name", "Smiths", tty=True)

    assert result.code == 0
    assert prompts == ["Shared album link: "]
    assert result.stdin.read_count == 0
    _assert_no_secrets(result.text)


@pytest.mark.parametrize(
    "argv",
    [
        ("library", "add", "smiths", "--name", LINK),
        ("library", "add", "smiths", f"--name={LINK}"),
        ("library", "add", LINK, "--name", "Smiths"),
        ("library", "set-link", LINK),
        ("library", "add", "smiths", "--name", "photos.ICLOUD.com/x"),
        ("library", "add", "smiths", "--name", "#B0SYNTHETIC1"),
        ("library", "add", "smiths", "--name", SS_LINK),
        ("library", "add", SS_LINK, "--name", "Smiths"),
        ("library", "add", "smiths", "--name", f"#{SS_TOKEN}"),
        ("library", "add", "smiths", f"--name=#{SS_TOKEN}"),
        ("library", "add", "smiths", "--name", "#A1_SYNTHTOKEN0123"),
        ("library", "set-link", "smiths", f"#{SS_TOKEN}"),
        ("library", "set-link", "smiths", "icloud.com/sharedalbum"),
        (LINK,),
    ],
)
def test_link_on_argv_is_refused_without_echo(cli: Cli, env: Env, argv: tuple[str, ...]) -> None:
    result = cli(*argv, stdin=LINK)

    assert result.code == 2
    assert result.out == ""
    assert result.err == "error: links are read from stdin, never from the command line\n"
    assert result.stdin.read_count == 0
    assert _stored_blob(env, "smiths") is None
    _assert_no_secrets(result.text)


@pytest.mark.parametrize("slug", ["Smiths", "..", "a/b", "a" * 33, "a_b", "smiths!"])
def test_invalid_slug_refused(cli: Cli, env: Env, slug: str) -> None:
    result = cli("library", "add", slug, "--name", "Smiths", stdin=LINK)

    assert result.code == 2
    assert "library id must be" in result.err
    assert result.stdin.read_count == 0


def test_default_slug_refused(cli: Cli) -> None:
    result = cli("library", "add", "default", "--name", "Default", stdin=LINK)

    assert result.code == 2
    assert result.err == "error: the default library already exists and is local\n"
    assert result.stdin.read_count == 0


@pytest.mark.parametrize("name", ["", "   ", "x" * 101, "tab\there"])
def test_invalid_name_refused(cli: Cli, name: str) -> None:
    result = cli("library", "add", "smiths", "--name", name, stdin=LINK)

    assert result.code == 2
    assert "--name must be 1-100 printable characters" in result.err
    assert result.stdin.read_count == 0


@pytest.mark.parametrize(
    ("stdin", "message"),
    [
        (f"http://photos.icloud.com/shared/album/{TOKEN}", "not a supported"),
        (f"https://example.test/shared/album/{TOKEN}", "not a supported"),
        (f"https://photos.icloud.com:8443/shared/album/{TOKEN}", "not a supported"),
        (f"https://photos.icloud.com/shared/album/{TOKEN}?x=1", "not a supported"),
        ("", "no link given"),
        ("\n  \n", "no link given"),
        ("x" * 5000, "expected one link on stdin"),
        (f"{LINK}\n{NEW_LINK}\n", "expected one link on stdin"),
        ("https://www.icloud.com/sharedalbum/", LEGACY_MESSAGE),
        ("https://www.icloud.com/sharedalbum/#", LEGACY_MESSAGE),
        ("https://www.icloud.com/sharedalbum/#B0SYNTH", LEGACY_MESSAGE),
        (f"{SS_LINK};LINKTOKENSYNTH", LEGACY_MESSAGE),
        (f"{SS_LINK}/LINKTOKENSYNTH", LEGACY_MESSAGE),
        (SS_LINK.replace("https://", "http://"), "not a supported"),
        (SS_LINK.replace("/sharedalbum/", "/sharedstreams/"), "not a supported"),
        (SS_LINK.replace("/sharedalbum/", "/en-us/sharedalbum/"), "not a supported"),
        (SS_LINK.replace("www.icloud.com", "share.icloud.com"), "not a supported"),
        (SS_LINK.replace("/#", "/?x=1#"), "not a supported"),
    ],
)
def test_malformed_link_refused(cli: Cli, env: Env, stdin: str, message: str) -> None:
    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=stdin)

    assert result.code == 2
    assert message in result.err
    assert "Upgrade Album" not in result.err
    assert result.out == ""
    _assert_no_secrets(result.text)
    assert _stored_blob(env, "smiths") is None


def test_duplicate_add_refused_before_reading_stdin(cli: Cli) -> None:
    _add_smiths(cli)

    result = cli("library", "add", "smiths", "--name", "Again", stdin=LINK)

    assert result.code == 1
    assert result.err == "error: library 'smiths' already exists\n"
    assert result.stdin.read_count == 0


def test_cap_reached_refused(cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", "1")
    _add_smiths(cli)

    result = cli("library", "add", "joneses", "--name", "Joneses", stdin=NEW_LINK)

    assert result.code == 1
    assert "reference library limit reached (1 of 1)" in result.err
    assert "FRAMEFLOW_MAX_REFERENCE_LIBRARIES" in result.err
    assert result.stdin.read_count == 0
    assert _stored_blob(env, "joneses") is None


def test_cap_zero_blocks_add(cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", "0")

    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=LINK)

    assert result.code == 1
    assert "(0 of 0)" in result.err


def test_cap_ignores_default(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", "1")

    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=LINK)

    assert result.code == 0


def test_cap_race_is_caught_by_the_transaction(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another add wins between the pre-check and the insert.
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", "1")
    original = LibraryRepository.count_reference
    calls = {"n": 0}

    def racing_count(self: LibraryRepository) -> int:
        calls["n"] += 1
        return 0 if calls["n"] == 1 else 1

    monkeypatch.setattr(LibraryRepository, "count_reference", racing_count)

    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=LINK)

    monkeypatch.setattr(LibraryRepository, "count_reference", original)
    assert result.code == 1
    assert "limit reached" in result.err
    assert _stored_blob(env, "smiths") is None


# key and settings


@pytest.mark.parametrize("command", [("add", "smiths", "--name", "Smiths"), ("set-link", "smiths")])
def test_missing_key_exits_3_before_reading_stdin(
    cli: Cli, monkeypatch: pytest.MonkeyPatch, command: tuple[str, ...]
) -> None:
    _add_smiths(cli)
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", "  ")

    result = cli("library", *command, stdin=NEW_LINK)

    assert result.code == 3
    assert result.err == "error: FRAMEFLOW_LINK_KEY is required to store a link\n"
    assert result.stdin.read_count == 0


def test_malformed_key_exits_3_without_echo(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_key = base64.b64encode(b"BADKEYSYNTHETIC!" * 2)[:-4].decode()
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", bad_key)

    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=LINK)

    assert result.code == 3
    assert "FRAMEFLOW_LINK_KEY must be 32 random bytes" in result.err
    assert bad_key not in result.text
    assert result.stdin.read_count == 0


def test_invalid_settings_name_the_setting_without_the_value(
    cli: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRAMEFLOW_MAX_REFERENCE_LIBRARIES", "-1SYNTHETICVALUE")

    result = cli("library", "list")

    assert result.code == 3
    assert result.err == "error: invalid settings: FRAMEFLOW_MAX_REFERENCE_LIBRARIES\n"


# list


def test_list_output_has_no_token(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    connection = sqlite3.connect(env.db)
    connection.execute("""
        INSERT INTO photos (library_id, content_hash, file_size, width, height, image_format,
                            modified_at, provider_asset_id)
        VALUES ('smiths', 'h1', 1, 1, 1, 'JPEG', '2026-12-06T00:00:00', 'a1')
        """)
    connection.execute(
        "UPDATE libraries SET last_synced_at = '2026-12-06T01:02:03', status = 'degraded', "
        "status_detail = 'detail with LINKTOKENSYNTH' WHERE id = 'smiths'"
    )
    connection.commit()
    connection.close()

    result = cli("library", "list")

    assert result.code == 0
    assert result.out.splitlines() == [
        "ID       NAME          PROVIDER  PHOTOS  LINK",
        "default  Default       local          0  -",
        "smiths   Smith Family  ck             1  link: set, last synced 2026-12-06T01:02:03Z, "
        "status degraded",
    ]
    _assert_no_secrets(result.text)


def test_list_counts_only_available_photos_and_remove_counts_all(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B8: PHOTOS matches what a display can show; remove still names every row."""

    _add_smiths(cli)
    connection = sqlite3.connect(env.db)
    for content_hash, asset, available in (("h1", "a1", 1), ("h2", "a2", 0)):
        connection.execute(
            """
            INSERT INTO photos (library_id, content_hash, file_size, width, height, image_format,
                                modified_at, provider_asset_id, available)
            VALUES ('smiths', ?, 1, 1, 1, 'JPEG', '2026-12-06T00:00:00', ?, ?)
            """,
            (content_hash, asset, available),
        )
    connection.commit()
    connection.close()

    listed = cli("library", "list")
    smiths = [line for line in listed.out.splitlines() if line.startswith("smiths")]
    assert smiths[0].split()[4] == "1"

    monkeypatch.setattr(builtins, "input", lambda _prompt="": "no")
    removing = cli("library", "remove", "smiths", tty=True)
    assert "This removes library smiths (Smith Family): 2 photos, 0 displays" in removing.out
    assert removing.code == 1


def test_missing_database_exits_3_and_creates_nothing(cli: Cli, env: Env) -> None:
    env.db.unlink()

    result = cli("library", "list")

    assert result.code == 3
    assert result.err.startswith("error: database not found: ")
    assert not env.db.exists()


def test_schema_mismatch_exits_3_without_migrating(cli: Cli, env: Env) -> None:
    connection = sqlite3.connect(env.db)
    connection.execute("UPDATE schema_version SET version = 6")
    connection.commit()
    connection.close()

    result = cli("library", "list")

    assert result.code == 3
    assert "database schema v6 does not match this FrameFlow (v10)" in result.err
    connection = sqlite3.connect(env.db)
    assert connection.execute("SELECT version FROM schema_version").fetchone() == (6,)
    connection.close()
    assert not list(env.db.parent.glob("*.bak"))


def test_unreadable_database_exits_3(cli: Cli, env: Env) -> None:
    env.db.write_bytes(b"not a database" * 100)

    result = cli("library", "list")

    assert result.code == 3
    assert "database could not be read" in result.err


# set-link


def test_set_link_replaces_blob_and_resets_sync_state(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    old_blob = _stored_blob(env, "smiths")
    connection = sqlite3.connect(env.db)
    connection.execute(
        "UPDATE libraries SET provider_state = '{\"zone\": \"synthetic\"}', status = 'revoked', "
        "status_detail = 'gone', throttled_until = '2026-12-07T00:00:00', "
        "last_synced_at = '2026-12-06T00:00:00' WHERE id = 'smiths'"
    )
    connection.commit()
    connection.close()

    result = cli("library", "set-link", "smiths", stdin=NEW_LINK)

    assert result.code == 0
    assert result.out == "updated link for smiths: link: set, last synced never, status ok\n"
    connection, repository = _repository(env)
    stored = repository.get("smiths")
    connection.close()
    assert stored is not None
    assert stored.link_token_enc is not None
    assert stored.link_token_enc != old_blob
    assert LinkCipher(KEY).decrypt("smiths", stored.link_token_enc) == NEW_TOKEN
    assert stored.provider_state is None
    assert stored.status == "ok"
    assert stored.status_detail is None
    assert stored.throttled_until is None
    assert stored.last_synced_at is None
    _assert_no_secrets(result.text)


def test_set_link_unknown_library_refused_before_reading_stdin(cli: Cli) -> None:
    result = cli("library", "set-link", "smiths", stdin=LINK)

    assert result.code == 1
    assert result.err == "error: no library 'smiths'\n"
    assert result.stdin.read_count == 0


def test_set_link_local_library_refused(cli: Cli) -> None:
    result = cli("library", "set-link", "default", stdin=LINK)

    assert result.code == 1
    assert result.err == "error: library 'default' is local and has no link\n"
    assert result.stdin.read_count == 0


def test_set_link_provider_mismatch_refused(cli: Cli, env: Env) -> None:
    connection = sqlite3.connect(env.db)
    connection.execute(
        "INSERT INTO libraries (id, name, provider, link_token_enc) "
        "VALUES ('streams', 'Streams', 'ss', 'AQ==synthetic')"
    )
    connection.commit()
    connection.close()

    result = cli("library", "set-link", "streams", stdin=LINK)

    assert result.code == 1
    assert "that link is for provider ck; library 'streams' is ss" in result.err
    assert _stored_blob(env, "streams") == "AQ==synthetic"


def test_set_link_legacy_link_on_a_ck_library_refused(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    before = _stored_blob(env, "smiths")

    result = cli("library", "set-link", "smiths", stdin=SS_LINK)

    assert result.code == 1
    assert result.err == "error: that link is for provider ss; library 'smiths' is ck\n"
    assert _stored_blob(env, "smiths") == before
    _assert_no_secrets(result.text)


def test_set_link_ck_link_on_an_ss_library_refused(cli: Cli, env: Env) -> None:
    assert cli("library", "add", "streams", "--name", "Streams", stdin=SS_LINK).code == 0
    before = _stored_blob(env, "streams")

    result = cli("library", "set-link", "streams", stdin=LINK)

    assert result.code == 1
    assert result.err == "error: that link is for provider ck; library 'streams' is ss\n"
    assert _stored_blob(env, "streams") == before
    _assert_no_secrets(result.text)


def test_set_link_replaces_a_legacy_link_with_another(cli: Cli, env: Env) -> None:
    assert cli("library", "add", "streams", "--name", "Streams", stdin=SS_LINK).code == 0

    result = cli("library", "set-link", "streams", stdin=NEW_SS_LINK)

    assert result.code == 0, result.err
    blob = _stored_blob(env, "streams")
    assert blob is not None
    assert LinkCipher(KEY).decrypt("streams", blob) == NEW_SS_TOKEN
    _assert_no_secrets(result.text)


# accept-sync


def _set_detail(env: Env, slug: str, status: str, detail: str | None) -> None:
    connection = open_existing(env.db)
    connection.execute(
        "UPDATE libraries SET status = ?, status_detail = ? WHERE id = ?", (status, detail, slug)
    )
    connection.commit()
    connection.close()


def test_accept_sync_marks_a_held_library(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    _set_detail(env, "smiths", "degraded", "anomaly")

    result = cli("library", "accept-sync", "smiths")

    assert result.code == 0
    assert result.out == "accepted held sync for smiths; it applies at the next poll\n"
    assert result.stdin.read_count == 0
    connection, repository = _repository(env)
    try:
        library = repository.get("smiths")
        assert library is not None
        assert (library.status, library.status_detail) == ("degraded", "anomaly-accepted")
    finally:
        connection.close()


def test_accept_sync_without_a_held_sync_fails(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    _set_detail(env, "smiths", "degraded", "link_revoked")

    result = cli("library", "accept-sync", "smiths")

    assert result.code == 1
    assert result.err == "error: library 'smiths' has no held sync; nothing to accept\n"


def test_accept_sync_twice_fails_the_second_time(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    _set_detail(env, "smiths", "degraded", "anomaly")

    assert cli("library", "accept-sync", "smiths").code == 0
    assert cli("library", "accept-sync", "smiths").code == 1


def test_accept_sync_unknown_library(cli: Cli) -> None:
    result = cli("library", "accept-sync", "smiths")

    assert result.code == 1
    assert result.err == "error: no library 'smiths'\n"


def test_accept_sync_local_library_refused(cli: Cli) -> None:
    result = cli("library", "accept-sync", "default")

    assert result.code == 1
    assert result.err == "error: library 'default' is local and is never held\n"


def test_accept_sync_bad_slug(cli: Cli) -> None:
    result = cli("library", "accept-sync", "Bad Slug")

    assert result.code == 2


# remove


def _cache(env: Env, recipe: str, slug: str) -> Path:
    directory = env.generated / "display" / recipe / slug
    directory.mkdir(parents=True)
    (directory / "photo.jpg").write_bytes(b"synthetic")
    return directory


def test_remove_on_a_terminal_needs_the_typed_id(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_smiths(cli)
    cache = _cache(env, "r1", "smiths")
    prompts: list[str] = []

    def typed(prompt: str = "") -> str:
        prompts.append(prompt)
        return "smiths\n"

    monkeypatch.setattr(builtins, "input", typed)

    result = cli("library", "remove", "smiths", tty=True)

    assert result.code == 0
    assert prompts == ["Type the library id to confirm: "]
    assert "This removes library smiths (Smith Family): 0 photos, 0 displays" in result.out
    assert f"Cache directory: {cache.resolve()}" in result.out
    assert result.out.endswith(
        "removed library smiths: 0 photos, 0 history rows, 0 displays, cache removed\n"
    )
    assert not cache.exists()
    assert _stored_blob(env, "smiths") is None


@pytest.mark.parametrize("answer", ["smith", "", None])
def test_remove_on_a_terminal_keeps_the_library_without_the_typed_id(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch, answer: str | None
) -> None:
    _add_smiths(cli)

    def typed(prompt: str = "") -> str:
        if answer is None:
            raise EOFError
        return answer

    monkeypatch.setattr(builtins, "input", typed)

    result = cli("library", "remove", "smiths", tty=True)

    assert result.code == 1
    assert result.err == "error: not removed\n"
    assert _stored_blob(env, "smiths") is not None


def test_remove_off_a_terminal_needs_yes(cli: Cli, env: Env) -> None:
    _add_smiths(cli)

    result = cli("library", "remove", "smiths", stdin="smiths\n")

    assert result.code == 2
    assert "refusing to remove without --yes" in result.err
    assert _stored_blob(env, "smiths") is not None


def test_remove_default_refused(cli: Cli) -> None:
    result = cli("library", "remove", "default", "--yes")

    assert result.code == 2
    assert result.err == "error: the default library cannot be removed\n"


def test_remove_unknown_library(cli: Cli) -> None:
    result = cli("library", "remove", "smiths", "--yes")

    assert result.code == 1
    assert result.err == "error: no library 'smiths'\n"


def test_remove_without_cache_directory(cli: Cli) -> None:
    _add_smiths(cli)

    result = cli("library", "remove", "smiths", "--yes")

    assert result.code == 0
    assert result.out.endswith("no cache directory\n")


def test_remove_does_not_follow_a_symlinked_cache_directory(
    cli: Cli, env: Env, tmp_path: Path
) -> None:
    _add_smiths(cli)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.jpg").write_bytes(b"synthetic")
    (env.generated / "display" / "r1").mkdir(parents=True)
    (env.generated / "display" / "r1" / "smiths").symlink_to(outside, target_is_directory=True)

    result = cli("library", "remove", "smiths", "--yes")

    assert result.code == 0
    assert (outside / "keep.jpg").exists()
    assert result.out.endswith("no cache directory\n")


def test_remove_reports_a_cache_it_could_not_delete(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _add_smiths(cli)
    cache = _cache(env, "r1", "smiths")

    def failing_rmtree(path: Path, onexc: Callable[..., object]) -> None:
        onexc(os.unlink, str(Path(path) / "photo.jpg"), PermissionError("synthetic"))

    monkeypatch.setattr("frameflow.services.libraries.shutil.rmtree", failing_rmtree)

    result = cli("library", "remove", "smiths", "--yes")

    assert result.code == 1
    assert result.out.endswith("cache not fully removed\n")
    assert "library rows removed; cache directory could not be fully removed" in result.err
    assert str(cache.resolve()) in result.err
    assert _stored_blob(env, "smiths") is None


# error guard


def test_argparse_error_never_echoes_values(cli: Cli) -> None:
    result = cli("library", "add", "smiths", "--name", "Smiths", "--bogus=SECRETSYNTHVALUE")

    assert result.code == 2
    assert "SECRETSYNTHVALUE" not in result.text
    assert result.err.endswith("error: invalid arguments (see usage above)\n")


def test_missing_required_option_names_it(cli: Cli) -> None:
    result = cli("library", "add", "smiths")

    assert result.code == 2
    assert "the following arguments are required: --name" in result.err


def test_help_exits_0(cli: Cli) -> None:
    result = cli("library", "--help")

    assert result.code == 0
    assert "add,list,set-link,accept-sync,remove" in result.out


def test_unexpected_error_has_no_traceback_and_is_redacted(
    cli: Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(self: LibraryRepository, library: object, limit: int) -> None:
        raise RuntimeError(f"boom {LINK} {TOKEN} {KEY_B64}")

    monkeypatch.setattr(LibraryRepository, "add_reference", explode)

    result = cli("library", "add", "smiths", "--name", "Smiths", stdin=LINK)

    assert result.code == 1
    assert result.err.startswith("error: unexpected RuntimeError: boom ")
    assert "Traceback" not in result.text
    _assert_no_secrets(result.text)


def test_keyboard_interrupt_exits_1(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(self: LibraryRepository) -> list[object]:
        raise KeyboardInterrupt

    monkeypatch.setattr(LibraryRepository, "list", interrupted)

    result = cli("library", "list")

    assert result.code == 1
    assert result.err == "error: interrupted\n"


def test_other_operational_error_is_unexpected(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: LibraryRepository) -> list[object]:
        raise sqlite3.OperationalError("no such table: libraries")

    monkeypatch.setattr(LibraryRepository, "list", broken)

    result = cli("library", "list")

    assert result.code == 1
    assert result.err == "error: unexpected OperationalError: no such table: libraries\n"


# concurrency


def test_busy_database_exits_1(cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _add_smiths(cli)
    monkeypatch.setattr(
        "frameflow.cli.main.open_existing", lambda path: open_existing(path, timeout=0.05)
    )
    holder = sqlite3.connect(env.db, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result = cli("library", "remove", "smiths", "--yes")
    finally:
        holder.execute("ROLLBACK")
        holder.close()

    assert result.code == 1
    assert result.err == "error: database busy; try again\n"
    assert _stored_blob(env, "smiths") is not None


def test_write_waits_for_the_lock_then_succeeds(cli: Cli, env: Env) -> None:
    _add_smiths(cli)
    holder = sqlite3.connect(env.db, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    release = threading.Timer(0.2, lambda: holder.execute("COMMIT"))
    release.start()
    try:
        result = cli("library", "remove", "smiths", "--yes")
    finally:
        release.join()
        holder.close()

    assert result.code == 0
    assert _stored_blob(env, "smiths") is None


# redaction scan (plan section 11)


def test_redaction_scan_across_commands(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    outputs: list[str] = []

    def record(*argv: str, stdin: str = "") -> None:
        outputs.append(cli(*argv, stdin=stdin).text)

    record("library", "add", "smiths", "--name", "Smiths", stdin=LINK)
    record("library", "add", "smiths", "--name", "Smiths", stdin=LINK)
    record("library", "add", "joneses", "--name", "Joneses", stdin=LINK + "?q=1")
    record("library", "add", "joneses", "--name", LINK)
    record("library", "list")
    record("library", "set-link", "smiths", stdin=NEW_LINK)
    record("library", "set-link", "smiths", stdin=f"http://x.test/{NEW_TOKEN}")
    record("library", "accept-sync", "smiths")
    record("library", "remove", "smiths")
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", "")
    record("library", "add", "joneses", "--name", "Joneses", stdin=LINK)
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", KEY_B64)

    blob = _stored_blob(env, "smiths")
    assert blob is not None
    database = env.db.read_bytes()
    for text in [*outputs, caplog.text]:
        _assert_no_secrets(text)
    for marker in SECRET_MARKERS:
        assert marker.encode() not in database
    assert KEY not in database
    assert blob.encode() in database  # the scan is meaningful: the ciphertext is there
    assert repr(SecretStr(KEY_B64)) == "SecretStr('**********')"
