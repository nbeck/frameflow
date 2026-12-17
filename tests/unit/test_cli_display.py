"""`frameflow admin display …` (ADR-0014, RM4b). Synthetic tokens only; no network."""

import base64
import hashlib
import io
import logging
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from pydantic import SecretStr

from frameflow.cli.main import EXIT_CONFIG, run
from frameflow.security.link_crypto import cipher_from_key, display_blob_version
from frameflow.storage import DisplayRepository, initialize_database, open_existing

pytestmark = pytest.mark.unit

KEY_B64 = base64.b64encode(b"KEYSYNTH" * 4).decode()
ENV_TOKEN = "ENVDISPLAYSYNTH" + "e" * 32
GENERATED = "GENDISPLAYSYNTH" + "g" * 28
GENERATED_HEX = hashlib.sha256(GENERATED.encode()).hexdigest()


class FakeStdin(io.StringIO):
    def __init__(self, text: str = "", tty: bool = False) -> None:
        super().__init__(text)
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
    token_calls: list[int]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.chdir(tmp_path)  # no real .env is read
    db = tmp_path / "data" / "frameflow.db"
    monkeypatch.setenv("FRAMEFLOW_DATABASE_PATH", str(db))
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(tmp_path / "data" / "generated"))
    monkeypatch.setenv("FRAMEFLOW_LINK_KEY", KEY_B64)
    monkeypatch.setenv("FRAMEFLOW_DISPLAY_TOKENS", f"kitchen={ENV_TOKEN}")
    connection = initialize_database(db)
    for slug in ("smiths", "jones"):
        connection.execute(
            "INSERT INTO libraries (id, name, provider) VALUES (?, ?, 'ck')", (slug, slug)
        )
    connection.commit()
    connection.close()

    calls: list[int] = []

    def token_urlsafe(nbytes: int) -> str:
        calls.append(nbytes)
        return GENERATED

    monkeypatch.setattr(secrets, "token_urlsafe", token_urlsafe)
    return Env(db=db, token_calls=calls)


@pytest.fixture
def cli(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Cli]:
    def invoke(*argv: str, stdin: str = "", tty: bool = False) -> Result:
        monkeypatch.setattr("sys.stdin", FakeStdin(stdin, tty))
        code = run(list(argv))
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err)

    yield invoke


def _rows(env: Env) -> list[tuple[str, str, str]]:
    connection = open_existing(env.db)
    try:
        return [
            (r[0], r[1], r[2])
            for r in connection.execute(
                "SELECT display_id, library_id, token_sha256 FROM displays ORDER BY display_id"
            )
        ]
    finally:
        connection.close()


def _ciphertext(env: Env, display_id: str = "smiths-kitchen") -> str | None:
    connection = open_existing(env.db)
    try:
        row = connection.execute(
            "SELECT token_ciphertext FROM displays WHERE display_id = ?", (display_id,)
        ).fetchone()
        return None if row is None else row[0]
    finally:
        connection.close()


def _add(cli: Cli, display_id: str = "smiths-kitchen", library: str = "smiths") -> Result:
    return cli("display", "add", display_id, "--library", library)


# add


def test_add_prints_the_token_once_and_stores_its_hash_and_ciphertext(
    cli: Cli, env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """R10 and B5; AD2a: the token is stored encrypted, never in plaintext."""

    caplog.set_level(logging.DEBUG)

    result = _add(cli)

    assert result.code == 0
    assert result.err == ""
    assert result.out.splitlines() == [
        "added display smiths-kitchen for library smiths",
        f"token (shown once; store it now): {GENERATED}",
        "display URL: https://<your-host>/displays/smiths-kitchen/photo.jpg?token=<token above>",
        "The URL is also stored encrypted; Show URL on /admin displays it again.",
    ]
    assert result.out.count(GENERATED) == 1
    assert env.token_calls == [32]
    assert _rows(env) == [("smiths-kitchen", "smiths", GENERATED_HEX)]
    raw = b"".join(p.read_bytes() for p in env.db.parent.glob("frameflow.db*"))
    assert GENERATED.encode() not in raw
    assert GENERATED_HEX.encode() in raw
    assert GENERATED not in caplog.text
    blob = _ciphertext(env)
    assert blob is not None
    assert blob.encode() in raw
    cipher = cipher_from_key(SecretStr(KEY_B64))
    assert cipher.decrypt_display_token("smiths-kitchen", blob) == GENERATED
    assert blob not in result.text
    assert blob not in caplog.text


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        pytest.param("https://frame.example.test/", "https://frame.example.test", id="set"),
        pytest.param("http://frame.example.test", "https://<your-host>", id="malformed"),
    ],
)
def test_add_prints_the_public_base_url_when_set(
    cli: Cli, monkeypatch: pytest.MonkeyPatch, value: str, shown: str
) -> None:
    """AD2b, Q2: the printed URL starts with FRAMEFLOW_PUBLIC_BASE_URL when it is usable."""

    monkeypatch.setenv("FRAMEFLOW_PUBLIC_BASE_URL", value)

    result = _add(cli)

    assert result.code == 0
    assert (
        f"display URL: {shown}/displays/smiths-kitchen/photo.jpg?token=<token above>"
        in result.out.splitlines()
    )


def test_add_without_the_link_key_is_a_config_error_before_any_token(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q3: no key, no token, no row."""

    monkeypatch.delenv("FRAMEFLOW_LINK_KEY")

    result = _add(cli)

    assert result.code == EXIT_CONFIG == 3
    assert result.out == ""
    assert result.err == "error: FRAMEFLOW_LINK_KEY is required to store the display URL\n"
    assert env.token_calls == []
    assert _rows(env) == []


def test_add_writes_at_the_key_version_the_stored_blobs_carry(cli: Cli, env: Env) -> None:
    """After a rotation to v2, a new display URL is a v2 blob, so the next rotation works."""

    v2 = cipher_from_key(SecretStr(KEY_B64), 2)
    connection = open_existing(env.db)
    connection.execute(
        "UPDATE libraries SET link_token_enc = ? WHERE id = 'jones'",
        (v2.encrypt("jones", "LINKSYNTH" + "l" * 10),),
    )
    connection.commit()
    connection.close()

    assert _add(cli).code == 0

    blob = _ciphertext(env)
    assert blob is not None
    assert display_blob_version("smiths-kitchen", blob) == 2
    assert v2.decrypt_display_token("smiths-kitchen", blob) == GENERATED


@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        pytest.param(
            ("kitchen", "--library", "smiths"),
            1,
            "display_id 'kitchen' is already used (FRAMEFLOW_DISPLAY_TOKENS)",
            id="id-in-env",
        ),
        pytest.param(
            ("existing", "--library", "jones"),
            1,
            "display_id 'existing' is already used (displays table)",
            id="id-in-table",
        ),
        pytest.param(
            ("hall", "--library", "default"),
            2,
            "displays for the default library are configured in FRAMEFLOW_DISPLAY_TOKENS",
            id="default-library",
        ),
        pytest.param(
            ("bad id!", "--library", "smiths"),
            2,
            "display id must be 1-64 characters from A-Z, a-z, 0-9, '-' and '_'",
            id="bad-id",
        ),
        pytest.param(
            ("hall", "--library", "Bad_Slug"),
            2,
            "library id must be 1-32 characters from a-z, 0-9 and '-'",
            id="bad-library-id",
        ),
        pytest.param(("hall", "--library", "nobody"), 1, "no library 'nobody'", id="no-library"),
    ],
)
def test_add_refusals_happen_before_any_token_exists(
    cli: Cli, env: Env, argv: tuple[str, ...], code: int, message: str
) -> None:
    """A12: duplicate ids (env or table) and bad input are refused before a token is made."""

    connection = open_existing(env.db)
    DisplayRepository(connection).add("existing", "smiths", "0" * 64)
    connection.close()

    result = cli("display", "add", *argv)

    assert result.code == code
    assert result.out == ""
    assert result.err == f"error: {message}\n"
    assert env.token_calls == []
    assert [row[0] for row in _rows(env)] == ["existing"]


def test_add_never_reuses_a_configured_token(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    issued = iter([ENV_TOKEN, GENERATED])
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _n: next(issued))

    result = _add(cli)

    assert result.code == 0
    assert _rows(env)[0][2] == GENERATED_HEX
    assert ENV_TOKEN not in result.text


def test_add_gives_up_after_repeated_collisions(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _n: ENV_TOKEN)

    result = _add(cli)

    assert result.code == 1
    assert result.err == "error: could not generate a unique token; try again\n"
    assert ENV_TOKEN not in result.text
    assert _rows(env) == []


def test_add_when_the_database_is_busy_prints_no_token(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B4: a busy database fails the add, and the unused token is never shown."""

    monkeypatch.setattr(
        "frameflow.cli.main.open_existing", lambda path: open_existing(path, timeout=0.05)
    )
    holder = sqlite3.connect(env.db)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result = _add(cli)
    finally:
        holder.rollback()
        holder.close()

    assert result.code == 1
    assert result.err == "error: database busy; try again\n"
    assert GENERATED not in result.text
    assert _rows(env) == []


def test_add_a_second_display_for_the_same_library(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _add(cli).code == 0
    monkeypatch.setattr(secrets, "token_urlsafe", lambda _n: "SECONDSYNTH" + "x" * 32)

    assert _add(cli, "smiths-hall").code == 0
    assert [row[:2] for row in _rows(env)] == [
        ("smiths-hall", "smiths"),
        ("smiths-kitchen", "smiths"),
    ]


# list


def test_list_shows_id_library_url_and_created_only(cli: Cli, env: Env) -> None:
    """Q4b: never the token, its hash or its ciphertext. URL says whether it is stored."""

    connection = open_existing(env.db)
    DisplayRepository(connection).add("existing", "jones", "0" * 64)  # added before v10
    connection.close()
    assert _add(cli).code == 0
    blob = _ciphertext(env)
    assert blob is not None

    result = cli("display", "list")

    assert result.code == 0
    lines = result.out.splitlines()
    assert lines[0].split() == ["ID", "LIBRARY", "URL", "CREATED"]
    assert lines[1].split()[:4] == ["existing", "jones", "not", "stored"]
    assert lines[2].split()[:3] == ["smiths-kitchen", "smiths", "stored"]
    assert len(lines) == 3
    assert GENERATED not in result.text
    assert GENERATED_HEX not in result.text
    assert blob not in result.text
    assert ENV_TOKEN not in result.text


def test_list_with_no_displays_prints_the_header(cli: Cli) -> None:
    result = cli("display", "list")

    assert result.code == 0
    assert result.out.split() == ["ID", "LIBRARY", "URL", "CREATED"]


# remove


def test_remove_with_yes(cli: Cli, env: Env) -> None:
    """B1."""

    assert _add(cli).code == 0

    result = cli("display", "remove", "smiths-kitchen", "--yes")

    assert result.code == 0
    assert result.out == "removed display smiths-kitchen\n"
    assert _rows(env) == []


def test_remove_confirms_on_a_terminal(cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _add(cli).code == 0
    prompts: list[str] = []

    def answer(prompt: str) -> str:
        prompts.append(prompt)
        return "smiths-kitchen\n"

    monkeypatch.setattr("builtins.input", answer)

    result = cli("display", "remove", "smiths-kitchen", tty=True)

    assert result.code == 0
    assert prompts == ["Type the display id to confirm: "]
    assert result.out == (
        "This removes display smiths-kitchen (library smiths). "
        "Its token stops working on the next request.\n"
        "removed display smiths-kitchen\n"
    )
    assert _rows(env) == []


@pytest.mark.parametrize("reply", ["wrong", EOFError()])
def test_remove_keeps_the_display_on_a_wrong_answer(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch, reply: str | EOFError
) -> None:
    assert _add(cli).code == 0

    def answer(_prompt: str) -> str:
        if isinstance(reply, EOFError):
            raise reply
        return reply

    monkeypatch.setattr("builtins.input", answer)

    result = cli("display", "remove", "smiths-kitchen", tty=True)

    assert result.code == 1
    assert result.err == "error: not removed\n"
    assert len(_rows(env)) == 1


@pytest.mark.parametrize(
    ("argv", "code", "message"),
    [
        pytest.param(
            ("smiths-kitchen",),
            2,
            "refusing to remove without --yes when stdin is not a terminal",
            id="no-yes-off-tty",
        ),
        pytest.param(
            ("kitchen", "--yes"),
            1,
            "display 'kitchen' is configured in FRAMEFLOW_DISPLAY_TOKENS; "
            "edit frameflow.env to remove it",
            id="env-display",
        ),
        pytest.param(("nobody", "--yes"), 1, "no display 'nobody'", id="unknown"),
        pytest.param(
            ("bad id!", "--yes"),
            2,
            "display id must be 1-64 characters from A-Z, a-z, 0-9, '-' and '_'",
            id="bad-id",
        ),
    ],
)
def test_remove_refusals(
    cli: Cli, env: Env, argv: tuple[str, ...], code: int, message: str
) -> None:
    assert _add(cli).code == 0

    result = cli("display", "remove", *argv)

    assert result.code == code
    assert result.err == f"error: {message}\n"
    assert len(_rows(env)) == 1


def test_remove_reports_a_display_removed_meanwhile(
    cli: Cli, env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _add(cli).code == 0
    monkeypatch.setattr(DisplayRepository, "remove", lambda self, display_id: False)

    result = cli("display", "remove", "smiths-kitchen", "--yes")

    assert result.code == 1
    assert result.err == "error: no display 'smiths-kitchen'\n"


# parser


def test_help_lists_the_display_group(cli: Cli) -> None:
    """B10."""

    top = cli("--help")
    group = cli("display", "--help")

    assert top.code == 0
    assert "{library,display,key}" in top.out
    assert group.code == 0
    assert "{add,list,remove}" in group.out


def test_a_link_in_argv_is_refused_before_parsing(cli: Cli, env: Env) -> None:
    """B10: the argv link guard covers the display group too."""

    result = cli("display", "add", "https://example.invalid/x", "--library", "smiths")

    assert result.code == 2
    assert result.err == "error: links are read from stdin, never from the command line\n"
    assert env.token_calls == []
