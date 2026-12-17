# SPDX-License-Identifier: Apache-2.0
"""No token, key, link or JWT in any /admin response or log line (ADR-0015, AD1).

Every page is scanned with a seeded database: a reference library with a stored (fake)
encrypted link, a table display with a token digest, and an environment display with history.
"""

import base64
import logging
import re
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from conftest import ADMIN_LINK_ENC, ADMIN_TABLE_TOKEN
from frameflow.api.admin.security import csrf_token
from frameflow.api.app import app, log_admin_page
from frameflow.api.dependencies import get_auth_config, get_settings
from frameflow.security.link_crypto import cipher_from_key

pytestmark = pytest.mark.integration

SECRETS = {
    "FRAMEFLOW_ADMIN_TOKEN": "synthetic-admin-token-" + "a" * 32,
    "FRAMEFLOW_DISPLAY_TOKENS": "kitchen=synthetic-kitchen-" + "k" * 32,
    "FRAMEFLOW_LINK_KEY": "synthetic-link-key-" + "l" * 32,
}
PAGES = [
    "/admin",
    "/admin/libraries",
    "/admin/libraries/default",
    "/admin/libraries/family",
    "/admin/displays",
    "/admin/displays/kitchen",
    "/admin/displays/hallway",
    "/admin/settings",
    "/admin/albums/new",
    "/admin/libraries/family/link",
    "/admin/libraries/family/remove",
]
ROUTES = [*PAGES, "/admin/static/admin.css", "/admin/no-such-page"]


def test_admin_responses_and_logs_never_contain_secrets(
    admin_page: Any,
    admin_data: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    get_auth_config.cache_clear()
    caplog.set_level(logging.DEBUG)
    client = TestClient(app)
    jwt = admin_page.token()
    denied = [
        admin_page.token(email="stranger@example.com"),
        admin_page.token(kid="no-such-kid"),
        admin_page.token(aud=["other"]),
        jwt + "x",
    ]

    log_admin_page(get_settings())
    responses = [
        client.get(path, headers={"Cf-Access-Jwt-Assertion": jwt}, follow_redirects=False)
        for path in ROUTES
    ]
    responses += [
        client.get("/admin/settings", headers={"Cf-Access-Jwt-Assertion": token})
        for token in denied
    ]
    responses.append(
        client.get("/admin/settings", params={"token": SECRETS["FRAMEFLOW_ADMIN_TOKEN"]})
    )
    assert [r.status_code for r in responses[: len(PAGES)]] == [200] * len(PAGES)
    displays_page = responses[PAGES.index("/admin/displays")].text
    assert "kitchen" in displays_page and "hallway" in displays_page

    forbidden = [
        *SECRETS.values(),
        "synthetic-kitchen-" + "k" * 32,
        ADMIN_LINK_ENC,
        ADMIN_TABLE_TOKEN,
        admin_data.digest,
        "aud-tag-" + "0" * 56,
        "example-team",
        "second@example.com",
        jwt,
        jwt.rsplit(".", 1)[1],
        *denied,
        *(token.rsplit(".", 1)[1] for token in denied),
    ]
    served = "\n".join(
        r.text + "\n" + "\n".join(f"{k}: {v}" for k, v in r.headers.items()) for r in responses
    )
    # httpx2 is the test client, not FrameFlow: it logs the full request URL.
    logged = "\n".join(record.getMessage() for record in caplog.records if record.name != "httpx2")
    assert "admin_access_denied" in logged
    for secret in forbidden:
        assert secret not in served, secret[:12]
        assert secret not in logged, secret[:12]
    # The operator's own email is on their page, but never in a log line.
    assert "operator@example.com" not in logged
    assert "stranger@example.com" not in logged


# --- Display actions (AD2b) ---------------------------------------------------------------

VALID_LINK_KEY = base64.b64encode(b"SCANKEY!" * 4).decode()
TOKEN_IN_URL = re.compile(r"\?token=([A-Za-z0-9_-]+)")


def test_display_actions_show_tokens_only_on_the_url_page(
    admin_page: Any,
    admin_data: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A token appears only in the body of the page that shows its URL; never in a log line,
    header or other page. The operator's email is logged only in admin_action lines."""

    secrets = {**SECRETS, "FRAMEFLOW_LINK_KEY": VALID_LINK_KEY}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    get_auth_config.cache_clear()
    cipher = cipher_from_key(SecretStr(VALID_LINK_KEY))
    stored = cipher.encrypt_display_token("hallway", ADMIN_TABLE_TOKEN)
    admin_data.connection.execute(
        "UPDATE displays SET token_ciphertext = ? WHERE display_id = 'hallway'", (stored,)
    )
    admin_data.connection.commit()
    caplog.set_level(logging.DEBUG)
    client = TestClient(app, base_url="https://frame.example.test", follow_redirects=False)
    jwt = admin_page.token()
    headers = {"Cf-Access-Jwt-Assertion": jwt}
    csrf = csrf_token("subject-1234")

    def post(path: str, token: str | None = csrf, **fields: str) -> Any:
        data = dict(fields) if token is None else {**fields, "csrf": token}
        return client.post(path, data=data, headers=headers)

    url_pages = [
        post("/admin/displays/hallway/url"),
        post("/admin/displays/new", display_id="porch", library_id="family"),
        post("/admin/displays/porch/new-url"),
    ]
    porch_before = admin_data.displays.get("porch")  # read after new-url: the latest row
    other = [
        client.get("/admin/displays/new", headers=headers),
        client.get("/admin/displays/hallway/new-url", headers=headers),
        client.get("/admin/displays/hallway/remove", headers=headers),
        post("/admin/displays/hallway/remove", confirm="nope"),
        post("/admin/displays/hallway/remove", confirm="hallway"),
        client.get("/admin/displays?removed=hallway", headers=headers),
        client.get("/admin/displays/porch", headers=headers),
        post("/admin/displays/new", display_id="porch", library_id="family"),
        post("/admin/displays/porch/url", token=None),
        post("/admin/displays/porch/new-url", token="0" * 64),
        post("/admin/displays/porch/url", token=csrf_token("someone-else")),
        post("/admin/displays/kitchen/url"),
    ]
    assert [r.status_code for r in url_pages] == [200, 200, 200]
    expected = [200, 200, 200, 400, 303, 200, 200, 400, 403, 403, 403, 404]
    assert [r.status_code for r in other] == expected
    tokens = [match.group(1) for r in url_pages for match in [TOKEN_IN_URL.search(r.text)] if match]
    assert len(tokens) == 3 and tokens[0] == ADMIN_TABLE_TOKEN
    assert porch_before is not None

    forbidden_everywhere = [
        *secrets.values(),
        "synthetic-kitchen-" + "k" * 32,
        ADMIN_LINK_ENC,
        stored,
        porch_before.token_ciphertext,
        porch_before.token_sha256,
        admin_data.digest,
        jwt,
        jwt.rsplit(".", 1)[1],
    ]
    headers_text = "\n".join(
        f"{k}: {v}" for r in [*url_pages, *other] for k, v in r.headers.items()
    )
    other_bodies = "\n".join(r.text for r in other)
    url_bodies = "\n".join(r.text for r in url_pages)
    lines = [record.getMessage() for record in caplog.records if record.name != "httpx2"]
    logged = "\n".join(lines)
    assert "admin_csrf_failed" in logged
    for secret in [*forbidden_everywhere, *tokens]:
        assert secret not in logged, secret[:12]
        assert secret not in headers_text, secret[:12]
        assert secret not in other_bodies, secret[:12]
    for secret in forbidden_everywhere:
        assert secret not in url_bodies, secret[:12]
    # The CSRF value is in every form, by design, but never logged or in a header.
    assert csrf not in logged
    assert csrf not in headers_text
    # The operator's email is logged only in the audit lines.
    assert [line for line in lines if "operator@example.com" in line] == [
        line for line in lines if line.startswith("admin_action:")
    ]
    assert "second@example.com" not in logged


# --- Add album (AD3a) ----------------------------------------------------------------------

ALBUM_TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
ALBUM_LINK = f"https://photos.icloud.com/shared/album/{ALBUM_TOKEN}"
LEGACY_TOKEN = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
LEGACY_LINK = f"https://www.icloud.com/sharedalbum/#{LEGACY_TOKEN}"


def test_add_album_never_shows_or_logs_the_link(
    admin_page: Any,
    admin_data: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The link, its token and the link key never appear in a body, header, log record
    (message, args or exception text) or console output; the new display token appears only
    on the URL page that shows it."""

    secrets = {**SECRETS, "FRAMEFLOW_LINK_KEY": VALID_LINK_KEY}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    get_auth_config.cache_clear()
    caplog.set_level(logging.DEBUG)
    client = TestClient(app, base_url="https://frame.example.test", follow_redirects=False)
    headers = {"Cf-Access-Jwt-Assertion": admin_page.token()}
    csrf = csrf_token("subject-1234")

    def add(token: str | None = csrf, **fields: str) -> Any:
        data = {"library_id": "jones", "name": "Jones", "link": ALBUM_LINK, "display_id": "porch"}
        data.update(fields)
        if token is not None:
            data["csrf"] = token
        return client.post("/admin/albums/new", data=data, headers=headers)

    def boom(*_args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"leak {kwargs['link_text']}")

    refused = [
        add(token=None),
        add(token="0" * 64),
        add(library_id="family"),
        add(display_id="hallway"),
        add(link=f"{ALBUM_LINK}?x=1"),
        add(link=f"{ALBUM_LINK} {ALBUM_LINK}"),
        add(link="https://www.icloud.com/sharedalbum/#"),
    ]
    with monkeypatch.context() as patch:
        patch.setattr("frameflow.api.admin.routes.add_album", boom)
        refused.append(add())
    admin_data.connection.execute(
        "CREATE TRIGGER fail_display BEFORE INSERT ON displays "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END"
    )
    refused.append(add())
    admin_data.connection.execute("DROP TRIGGER fail_display")
    added = [add(), add(library_id="smiths", link=LEGACY_LINK, display_id="yard")]
    refused.append(add(library_id="browns", link=ALBUM_LINK, display_id="porch"))

    assert [r.status_code for r in refused] == [403, 403, 400, 400, 400, 400, 400, 500, 503, 400]
    assert [r.status_code for r in added] == [200, 200]
    tokens = [m.group(1) for r in added for m in [TOKEN_IN_URL.search(r.text)] if m]
    assert len(tokens) == 2

    form = client.get("/admin/albums/new", headers=headers)
    link_inputs = [
        tag
        for r in [form, *refused, *added]
        for tag in re.findall(r"<input[^>]*name=\"link\"[^>]*>", r.text)
    ]
    assert len(link_inputs) == 9  # the form, and the 8 refusals past the CSRF check
    for tag in link_inputs:
        assert 'type="password"' in tag and "value=" not in tag

    out, err = capsys.readouterr()
    records = [record for record in caplog.records if record.name != "httpx2"]
    logged = "\n".join(
        f"{r.getMessage()} {r.args!r} {r.exc_text or ''} {r.exc_info!r}" for r in records
    )
    headers_text = "\n".join(f"{k}: {v}" for r in [*refused, *added] for k, v in r.headers.items())
    refused_bodies = "\n".join(r.text for r in refused)
    added_bodies = "\n".join(r.text for r in added)
    link_secrets = [ALBUM_LINK, ALBUM_TOKEN, LEGACY_LINK, LEGACY_TOKEN, VALID_LINK_KEY]
    for secret in link_secrets:
        for text in (logged, headers_text, refused_bodies, added_bodies, out, err):
            assert secret not in text, secret[:12]
    for secret in tokens:
        for text in (logged, headers_text, refused_bodies, out, err):
            assert secret not in text, secret[:12]
    assert "admin_action_failed: action=add_album error=RuntimeError" in logged


def test_library_actions_never_show_or_log_the_link(
    admin_page: Any,
    admin_data: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Replace link, Accept held sync and Remove library (AD3b): the link, its token and the
    link key never appear in a body, header, log record or console output, on success or on
    any refusal; every link input is a password field with no value."""

    secrets = {**SECRETS, "FRAMEFLOW_LINK_KEY": VALID_LINK_KEY}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(tmp_path / "generated"))
    get_settings.cache_clear()
    get_auth_config.cache_clear()
    caplog.set_level(logging.DEBUG)
    client = TestClient(app, base_url="https://frame.example.test", follow_redirects=False)
    headers = {"Cf-Access-Jwt-Assertion": admin_page.token()}
    csrf = csrf_token("subject-1234")
    connection = admin_data.connection

    def post(path: str, token: str | None = csrf, **fields: str) -> Any:
        data = dict(fields)
        if token is not None:
            data["csrf"] = token
        return client.post(f"/admin/libraries/family/{path}", data=data, headers=headers)

    def relink(token: str | None = csrf, link: str = ALBUM_LINK) -> Any:
        return post("link", token, link=link)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        link = _args[3] if len(_args) > 3 else _kwargs["link"]
        raise RuntimeError(f"leak {link.token} {ALBUM_LINK}")

    connection.execute("UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    connection.commit()
    refused = [
        relink(token=None),
        relink(token="0" * 64),
        relink(link=LEGACY_LINK),
        relink(link=f"{ALBUM_LINK}?x=1"),
        relink(link=f"{ALBUM_LINK} {ALBUM_LINK}"),
        relink(link="https://www.icloud.com/sharedalbum/#"),
        post("accept-sync", token=None),
        post("remove", token="0" * 64, confirm="family"),
        post("remove", confirm="Family"),
    ]
    with monkeypatch.context() as patch:
        patch.setattr("frameflow.api.admin.routes.replace_link", boom)
        refused.append(relink())
    connection.execute(
        "CREATE TRIGGER fail_update BEFORE UPDATE ON libraries "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END"
    )
    refused.append(relink())
    refused.append(post("accept-sync"))
    connection.execute("DROP TRIGGER fail_update")
    with monkeypatch.context() as patch:
        patch.delenv("FRAMEFLOW_LINK_KEY")
        get_settings.cache_clear()
        refused.append(relink())
    get_settings.cache_clear()
    done = [relink()]  # a new link clears the hold, so hold again before accepting
    connection.execute("UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    connection.commit()
    done.append(post("accept-sync"))
    refused.append(post("accept-sync"))  # nothing held any more
    pages = [
        client.get(path, headers=headers)
        for path in (
            "/admin/libraries/family/link",
            "/admin/libraries/family?done=relinked",
            "/admin/libraries/family/remove",
        )
    ]
    done.append(post("remove", confirm="family"))
    pages.append(client.get("/admin/libraries?removed=family", headers=headers))

    assert [r.status_code for r in refused] == [
        403, 403, 400, 400, 400, 400, 403, 403, 400, 500, 503, 503, 503, 409
    ]  # fmt: skip
    assert [r.status_code for r in done] == [303, 303, 303]
    assert [r.status_code for r in pages] == [200, 200, 200, 200]

    link_inputs = [
        tag
        for r in [*refused, *pages]
        for tag in re.findall(r"<input[^>]*name=\"link\"[^>]*>", r.text)
    ]
    assert len(link_inputs) == 8  # the form, and the 7 link refusals past the CSRF check
    for tag in link_inputs:
        assert 'type="password"' in tag and "value=" not in tag

    out, err = capsys.readouterr()
    records = [record for record in caplog.records if record.name != "httpx2"]
    logged = "\n".join(
        f"{r.getMessage()} {r.args!r} {r.exc_text or ''} {r.exc_info!r}" for r in records
    )
    responses = [*refused, *done, *pages]
    headers_text = "\n".join(f"{k}: {v}" for r in responses for k, v in r.headers.items())
    bodies = "\n".join(r.text for r in responses)
    for secret in [ALBUM_LINK, ALBUM_TOKEN, LEGACY_LINK, LEGACY_TOKEN, VALID_LINK_KEY]:
        for text in (logged, headers_text, bodies, out, err):
            assert secret not in text, secret[:12]
    assert "admin_action_failed: action=replace_link error=RuntimeError" in logged
