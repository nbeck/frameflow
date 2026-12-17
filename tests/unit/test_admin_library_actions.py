# SPDX-License-Identifier: Apache-2.0
"""Admin library actions: Replace link, Accept held sync, Remove library (ADR-0015, AD3b).

Synthetic links only; no Apple call is made.
"""

# ruff: noqa: F811 - the `actions` fixture is imported from the AD2b tests

import hashlib
import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_admin_display_actions import (  # the AD2b harness, reused as is
    Actions,
    actions,  # noqa: F401 - fixture
)

from conftest import ADMIN_EMAIL, ADMIN_LINK_ENC, ADMIN_TABLE_TOKEN
from frameflow.api.admin.routes import (
    CACHE_LEFT,
    DB_BUSY,
    DONE_NOTICES,
    MISMATCH,
    NO_KEY,
    NOT_HELD,
    RESTART_TO_SYNC,
    SYNC_DISABLED,
    UNEXPECTED,
)
from frameflow.api.app import app
from frameflow.api.dependencies import get_reference_sync_state, get_settings
from frameflow.domain import DisplayEvent, Library
from frameflow.storage import DisplayRepository

pytestmark = pytest.mark.unit

CK_TOKEN = "LINKTOKENSYNTH0123456789abcd"  # noqa: S105 - synthetic
CK_LINK = f"https://photos.icloud.com/shared/album/{CK_TOKEN}"
SS_TOKEN = "B0" + "SYNTHETICTOKEN" * 4 + "SYNTH" + "_" + "SYNTHETICTOKEN"
SS_LINK = f"https://www.icloud.com/sharedalbum/#{SS_TOKEN}"
LINK_INPUT = re.compile(r"<input[^>]*\bname=\"link\"[^>]*>")
LEGACY_TO_CURRENT = (
    "That is a legacy album link; this library uses current album links. "
    "To change form, add a new library."
)
CURRENT_TO_LEGACY = (
    "That is a current album link; this library uses legacy album links. "
    "To change form, add a new library."
)
JONES_ENC = "jones-enc"  # synthetic, never decrypted
JONES_TOKEN = "jones-display-token-" + "j" * 32


@pytest.fixture(autouse=True)
def no_apple(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Library actions never fetch: building a provider fails the test. The display cache
    lives under tmp_path, never the project's data folder."""

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("library actions must not reach a provider")

    monkeypatch.setattr("frameflow.services.reference_fetch.reference_provider_factory", refuse)
    monkeypatch.setattr("frameflow.workers.reference_sync.reference_provider_factory", refuse)
    monkeypatch.setenv("FRAMEFLOW_GENERATED_PATH", str(tmp_path / "generated"))
    get_settings.cache_clear()
    yield
    if hasattr(app.state, "reference_worker_running"):
        del app.state.reference_worker_running
    get_reference_sync_state().forget("family")
    get_reference_sync_state().forget("jones")
    get_settings.cache_clear()


def _audit_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("admin_action:")]


def _audit(action: str, library: str, outcome: str) -> str:
    return (
        f"admin_action: email={ADMIN_EMAIL} action={action} library_id={library} "
        f"display_id=- outcome={outcome}"
    )


def _library(state: Actions, library_id: str = "family") -> Library | None:
    return state.data.libraries.get(library_id)


def _set(state: Actions, sql: str, *params: object) -> None:
    state.data.connection.execute(sql, params)
    state.data.connection.commit()


def _add_legacy(state: Actions) -> None:
    state.data.libraries.add_reference(
        Library(
            id="streams",
            name="Streams",
            provider="ss",
            link_token_enc=state.cipher.encrypt("streams", SS_TOKEN),
        ),
        limit=10,
    )


def _no_link(text: str) -> None:
    for secret in (CK_LINK, CK_TOKEN, SS_LINK, SS_TOKEN):
        assert secret not in text


def _generated() -> Path:
    return Path(get_settings().generated_path)


def _cache(recipe: str, slug: str) -> Path:
    directory = _generated() / "display" / recipe / slug
    directory.mkdir(parents=True)
    (directory / "photo.jpg").write_bytes(b"synthetic")
    return directory


def _photo(state: Actions, library_id: str, content_hash: str, display_id: str) -> None:
    _set(
        state,
        """
        INSERT INTO photos (library_id, content_hash, file_size, width, height, image_format,
                            modified_at, provider_asset_id)
        VALUES (?, ?, 1, 1, 1, 'JPEG', '2026-12-06T00:00:00', ?)
        """,
        library_id,
        content_hash,
        f"asset-{content_hash}",
    )
    state.data.history.record(
        library_id,
        DisplayEvent(
            photo_id=content_hash,
            client_id=display_id,
            displayed_at=datetime.now(UTC) - timedelta(hours=1),
        ),
    )


def _count(state: Actions, sql: str, *params: object) -> int:
    return int(state.data.connection.execute(sql, params).fetchone()[0])


# --- Library page -------------------------------------------------------------------------


def test_library_page_has_the_actions(actions: Actions) -> None:
    page = actions.get("/admin/libraries/family").text

    assert 'href="/admin/libraries/family/link">Replace link' in page
    assert 'href="/admin/libraries/family/remove">Remove library' in page
    assert "accept-sync" not in page  # nothing is held


def test_default_library_page_has_no_actions(actions: Actions) -> None:
    page = actions.get("/admin/libraries/default").text

    assert "/link" not in page and "/remove" not in page and "accept-sync" not in page


def test_libraries_lede_names_the_page_actions(actions: Actions) -> None:
    page = actions.get("/admin/libraries").text

    assert "Open a library to replace its link or remove it." in page
    assert "frameflow admin library command" not in page


# --- Replace link -------------------------------------------------------------------------


def test_link_form(actions: Actions) -> None:
    response = actions.get("/admin/libraries/family/link")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'action="/admin/libraries/family/link"' in response.text
    link = LINK_INPUT.search(response.text)
    assert link is not None
    assert 'type="password"' in link.group(0) and "value=" not in link.group(0)
    assert "turned the link off and on again, or upgraded the album" in response.text


@pytest.mark.parametrize("library_id", ["default", "nobody", "Bad_ID"])
@pytest.mark.parametrize("page", ["link", "remove"])
def test_action_pages_404(actions: Actions, library_id: str, page: str) -> None:
    response = actions.get(f"/admin/libraries/{library_id}/{page}")

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


def test_replace_link(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    _set(
        actions,
        "UPDATE libraries SET provider_state = '{\"zone\": \"synthetic\"}', status = 'revoked', "
        "status_detail = 'anomaly', throttled_until = '2026-12-06T00:00:00', "
        "last_synced_at = '2026-12-06T00:00:00' WHERE id = 'family'",
    )
    hallway = actions.row("hallway")
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/link", link=CK_LINK)

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/libraries/family?done=relinked"
    assert response.headers["cache-control"] == "no-store"
    library = _library(actions)
    assert library is not None and library.link_token_enc is not None
    assert actions.cipher.decrypt("family", library.link_token_enc) == CK_TOKEN
    assert library.provider == "ck"
    assert library.status == "ok"
    assert library.status_detail is None
    assert library.provider_state is None
    assert library.last_synced_at is None
    assert actions.row("hallway") == hallway  # displays and their URLs do not change
    assert _audit_lines(caplog) == [_audit("replace_link", "family", "ok")]
    _no_link(caplog.text)


def test_relinked_notice_and_restart_note_when_the_worker_is_off(actions: Actions) -> None:
    page = actions.get("/admin/libraries/family?done=relinked").text

    assert DONE_NOTICES["relinked"] in page
    assert SYNC_DISABLED in page  # the test settings leave the worker setting off


def test_relinked_notice_without_restart_note_when_the_worker_runs(actions: Actions) -> None:
    app.state.reference_worker_running = True

    page = actions.get("/admin/libraries/family?done=relinked").text

    assert DONE_NOTICES["relinked"] in page
    assert RESTART_TO_SYNC not in page and SYNC_DISABLED not in page


def test_unknown_done_value_shows_no_notice(actions: Actions) -> None:
    page = actions.get("/admin/libraries/family?done=<b>x</b>").text

    assert "<b>x</b>" not in page and 'class="notice ok"' not in page


def test_replace_link_refuses_a_legacy_link_for_a_current_library(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/link", link=SS_LINK)

    assert response.status_code == 400
    assert LEGACY_TO_CURRENT in response.text
    library = _library(actions)
    assert library is not None and library.link_token_enc == ADMIN_LINK_ENC
    assert _audit_lines(caplog) == [_audit("replace_link", "family", "refused")]
    _no_link(response.text)
    _no_link(caplog.text)


def test_replace_link_refuses_a_current_link_for_a_legacy_library(actions: Actions) -> None:
    _add_legacy(actions)
    before = _library(actions, "streams")

    response = actions.post("/admin/libraries/streams/link", link=CK_LINK)

    assert response.status_code == 400
    assert CURRENT_TO_LEGACY in response.text
    assert _library(actions, "streams") == before


def test_replace_legacy_link(actions: Actions) -> None:
    _add_legacy(actions)
    new_token = SS_TOKEN.replace("B0", "C1", 1)

    response = actions.post(
        "/admin/libraries/streams/link", link=f"https://www.icloud.com/sharedalbum/#{new_token}"
    )

    assert response.status_code == 303
    library = _library(actions, "streams")
    assert library is not None and library.link_token_enc is not None
    assert actions.cipher.decrypt("streams", library.link_token_enc) == new_token


@pytest.mark.parametrize(
    "link",
    [
        pytest.param(f"{CK_LINK}?x=1", id="query"),
        pytest.param(CK_LINK.replace("https", "http"), id="http"),
        pytest.param("https://www.icloud.com/sharedalbum/#", id="cut-short"),
        pytest.param("", id="empty"),
        pytest.param(f"{CK_LINK} {CK_LINK}", id="two"),
    ],
)
def test_replace_link_refuses_a_malformed_link(
    actions: Actions, caplog: pytest.LogCaptureFixture, link: str
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/link", link=link)

    assert response.status_code == 400
    assert 'class="notice error"' in response.text
    library = _library(actions)
    assert library is not None and library.link_token_enc == ADMIN_LINK_ENC
    tag = LINK_INPUT.search(response.text)
    assert tag is not None and "value=" not in tag.group(0)
    assert _audit_lines(caplog) == [_audit("replace_link", "family", "refused")]
    _no_link(response.text)


def test_replace_link_without_the_key(actions: Actions, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRAMEFLOW_LINK_KEY")
    get_settings.cache_clear()

    response = actions.post("/admin/libraries/family/link", link=CK_LINK)

    assert response.status_code == 503
    assert NO_KEY in response.text
    library = _library(actions)
    assert library is not None and library.link_token_enc == ADMIN_LINK_ENC


def test_replace_link_database_error(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    _set(
        actions,
        "CREATE TRIGGER fail_update BEFORE UPDATE ON libraries "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END",
    )
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/link", link=CK_LINK)

    assert response.status_code == 503
    assert DB_BUSY in response.text
    assert _audit_lines(caplog) == [_audit("replace_link", "family", "error")]


def test_replace_link_unexpected_error_logs_type_and_frames_only(
    actions: Actions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_repository: Any, _cipher: Any, _library: Any, link: Any) -> None:
        raise RuntimeError(f"leak {link.token}")

    monkeypatch.setattr("frameflow.api.admin.routes.replace_link", boom)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/link", link=CK_LINK)

    assert response.status_code == 500
    assert UNEXPECTED in response.text
    failed = [r for r in caplog.records if r.getMessage().startswith("admin_action_failed:")]
    assert len(failed) == 1
    assert "action=replace_link error=RuntimeError frames=" in failed[0].getMessage()
    assert failed[0].exc_info is None and failed[0].exc_text is None
    _no_link(caplog.text)
    assert _audit_lines(caplog) == [_audit("replace_link", "family", "error")]


@pytest.mark.parametrize(("library_id", "logged"), [("default", "default"), ("nobody", "nobody")])
def test_replace_link_404(
    actions: Actions, caplog: pytest.LogCaptureFixture, library_id: str, logged: str
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post(f"/admin/libraries/{library_id}/link", link=CK_LINK)

    assert response.status_code == 404
    assert _audit_lines(caplog) == [_audit("replace_link", logged, "not_found")]
    _no_link(response.text)


# --- Accept held sync ---------------------------------------------------------------------


def test_accept_button_only_when_held(actions: Actions) -> None:
    _set(actions, "UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")

    page = actions.get("/admin/libraries/family").text

    assert 'action="/admin/libraries/family/accept-sync"' in page
    assert "It applies at the next scheduled poll." in page


def test_accept_held_sync(actions: Actions, caplog: pytest.LogCaptureFixture) -> None:
    _set(actions, "UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/accept-sync")

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/libraries/family?done=accepted"
    library = _library(actions)
    assert library is not None
    assert library.status_detail == "anomaly-accepted"
    assert library.link_token_enc == ADMIN_LINK_ENC
    assert _audit_lines(caplog) == [_audit("accept_sync", "family", "ok")]
    page = actions.get("/admin/libraries/family?done=accepted").text
    assert DONE_NOTICES["accepted"] in page
    assert 'action="/admin/libraries/family/accept-sync"' not in page


@pytest.mark.parametrize("detail", [None, "anomaly-accepted"])
def test_accept_when_not_held_is_409(
    actions: Actions, caplog: pytest.LogCaptureFixture, detail: str | None
) -> None:
    _set(actions, "UPDATE libraries SET status_detail = ? WHERE id = 'family'", detail)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/accept-sync")

    assert response.status_code == 409
    assert NOT_HELD in response.text
    library = _library(actions)
    assert library is not None and library.status_detail == detail
    assert _audit_lines(caplog) == [_audit("accept_sync", "family", "refused")]


def test_accept_database_error(actions: Actions) -> None:
    _set(actions, "UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    _set(
        actions,
        "CREATE TRIGGER fail_update BEFORE UPDATE ON libraries "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END",
    )

    response = actions.post("/admin/libraries/family/accept-sync")

    assert response.status_code == 503
    assert DB_BUSY in response.text


@pytest.mark.parametrize("library_id", ["default", "nobody"])
def test_accept_404(actions: Actions, library_id: str) -> None:
    assert actions.post(f"/admin/libraries/{library_id}/accept-sync").status_code == 404


# --- Remove library -----------------------------------------------------------------------


def _seed_jones(state: Actions) -> None:
    """A second reference library with a photo, history, a display and cache folders."""

    state.data.libraries.add_reference(
        Library(id="jones", name="Jones", provider="ck", link_token_enc=JONES_ENC),
        limit=10,
    )
    state.data.displays.add("porch", "jones", hashlib.sha256(JONES_TOKEN.encode()).hexdigest())
    _photo(state, "jones", "jones-hash", "porch")


def test_remove_confirm_page(actions: Actions) -> None:
    _photo(actions, "family", "family-hash", "hallway")

    response = actions.get("/admin/libraries/family/remove")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "This deletes Family's 1 photo, their history, cached images and its 1 display." in (
        response.text
    )
    assert 'name="confirm"' in response.text


def test_remove_mismatch_removes_nothing(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    cache = _cache("r1", "family")
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/remove", confirm="Family")

    assert response.status_code == 400
    assert MISMATCH in response.text
    assert _library(actions) is not None
    assert actions.row("hallway") is not None
    assert cache.is_dir()
    assert _audit_lines(caplog) == [_audit("remove_library", "family", "refused")]


def test_remove_library_leaves_other_libraries_untouched(
    actions: Actions, caplog: pytest.LogCaptureFixture
) -> None:
    _seed_jones(actions)
    _photo(actions, "family", "family-hash", "hallway")
    family_caches = [_cache("r1", "family"), _cache("r2", "family")]
    jones_caches = [_cache("r1", "jones"), _cache("r2", "jones")]
    state = get_reference_sync_state()
    now = datetime.now(UTC)
    state.record("family", "applied", now)
    state.record("jones", "applied", now)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/remove", confirm="family")

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/libraries?removed=family"
    assert _library(actions) is None
    assert actions.row("hallway") is None
    assert _count(actions, "SELECT COUNT(*) FROM photos WHERE library_id = 'family'") == 0
    assert _count(actions, "SELECT COUNT(*) FROM photo_history WHERE photo_id = 'family-hash'") == 0
    assert not any(path.exists() for path in family_caches)
    assert "family" not in state.snapshot()
    # The other library keeps its rows, display token, history, caches and last poll.
    assert _library(actions, "jones") is not None
    porch = DisplayRepository(actions.data.connection).get("porch")
    assert porch is not None
    assert porch.token_sha256 == hashlib.sha256(JONES_TOKEN.encode()).hexdigest()
    assert _count(actions, "SELECT COUNT(*) FROM photos WHERE library_id = 'jones'") == 1
    assert _count(actions, "SELECT COUNT(*) FROM photo_history WHERE photo_id = 'jones-hash'") == 1
    assert all((path / "photo.jpg").is_file() for path in jones_caches)
    assert "jones" in state.snapshot()
    # The default library and its history are untouched too.
    assert _library(actions, "default") is not None
    assert _count(actions, "SELECT COUNT(*) FROM photo_history WHERE photo_id = 'hash-1'") == 1
    assert _audit_lines(caplog) == [_audit("remove_library", "family", "ok")]

    page = actions.get("/admin/libraries?removed=family")
    assert "Library family removed." in page.text
    assert CACHE_LEFT not in page.text


def test_remove_reports_a_cache_it_could_not_delete(
    actions: Actions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = _cache("r1", "family")

    def failing_rmtree(path: Path, onexc: Callable[..., object]) -> None:
        onexc(Path.unlink, str(Path(path) / "photo.jpg"), PermissionError("synthetic"))

    monkeypatch.setattr("frameflow.services.libraries.shutil.rmtree", failing_rmtree)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post("/admin/libraries/family/remove", confirm="family")

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/libraries?removed=family&cache_left=1"
    assert _library(actions) is None  # the rows stay removed
    warnings = [r for r in caplog.records if r.getMessage().startswith("admin_cache_not_removed:")]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    assert f"library_id=family path={cache.resolve()}" in warnings[0].getMessage()
    page = actions.get("/admin/libraries?removed=family&cache_left=1").text
    assert CACHE_LEFT in page


@pytest.mark.parametrize("removed", ["Bad_ID", "<script>"])
def test_removed_notice_only_for_a_valid_id(actions: Actions, removed: str) -> None:
    page = actions.client.get(
        "/admin/libraries",
        params={"removed": removed, "cache_left": "1"},
        headers=actions.page.headers(),
    ).text

    assert "removed." not in page and CACHE_LEFT not in page


def test_remove_database_error(actions: Actions) -> None:
    _set(
        actions,
        "CREATE TRIGGER fail_delete BEFORE DELETE ON libraries "
        "BEGIN SELECT RAISE(ABORT, 'forced'); END",
    )

    response = actions.post("/admin/libraries/family/remove", confirm="family")

    assert response.status_code == 503
    assert DB_BUSY in response.text
    assert _library(actions) is not None
    assert actions.row("hallway") is not None


@pytest.mark.parametrize("library_id", ["default", "nobody"])
def test_remove_404(actions: Actions, library_id: str) -> None:
    response = actions.post(f"/admin/libraries/{library_id}/remove", confirm=library_id)

    assert response.status_code == 404
    assert _library(actions, "default") is not None


# --- CSRF and Access ----------------------------------------------------------------------

POSTS = [
    ("/admin/libraries/family/link", {"link": CK_LINK}),
    ("/admin/libraries/family/accept-sync", {}),
    ("/admin/libraries/family/remove", {"confirm": "family"}),
]


@pytest.mark.parametrize(("path", "fields"), POSTS)
@pytest.mark.parametrize(
    "csrf", [pytest.param(None, id="missing"), pytest.param("0" * 64, id="wrong")]
)
def test_csrf_failure_changes_nothing(
    actions: Actions,
    caplog: pytest.LogCaptureFixture,
    path: str,
    fields: dict[str, str],
    csrf: str | None,
) -> None:
    _set(actions, "UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    before = _library(actions)
    caplog.set_level(logging.INFO, logger="frameflow")

    response = actions.post(path, csrf=csrf, **fields)

    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert "This form expired. Go back and try again." in response.text
    assert 'href="/admin/libraries/family">Go back' in response.text
    assert _library(actions) == before
    assert actions.row("hallway") is not None
    assert _audit_lines(caplog) == []
    _no_link(response.text)
    _no_link(caplog.text)


@pytest.mark.parametrize(("path", "fields"), POSTS)
def test_post_without_access_is_the_access_denial(
    actions: Actions, path: str, fields: dict[str, str]
) -> None:
    _set(actions, "UPDATE libraries SET status_detail = 'anomaly' WHERE id = 'family'")
    before = _library(actions)

    response = actions.client.post(path, data=fields)

    assert response.status_code == 403
    assert "This form expired" not in response.text
    assert _library(actions) == before


def test_table_token_still_authenticates_after_relink(actions: Actions) -> None:
    """Replace link leaves the display's digest alone, so its URL keeps working."""

    actions.post("/admin/libraries/family/link", link=CK_LINK)

    row = actions.row("hallway")
    assert row is not None
    assert row.token_sha256 == hashlib.sha256(ADMIN_TABLE_TOKEN.encode()).hexdigest()
