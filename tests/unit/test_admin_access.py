# SPDX-License-Identifier: Apache-2.0
"""The /admin Access JWT check, the off switch and the response headers (ADR-0015, AD1a)."""

import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import iter_route_contexts
from fastapi.testclient import TestClient

from frameflow.api.app import app, log_admin_page
from frameflow.api.dependencies import get_access_key_set, get_admin_page_settings, get_settings
from frameflow.security.access_jwt import (
    KEY_MAX_AGE_SECONDS,
    AccessDeniedError,
    AccessKeySet,
    parse_certs,
)

pytestmark = pytest.mark.unit

ADMIN_TOKEN = "admin-bearer-" + "a" * 32
KITCHEN_TOKEN = "kitchen-display-" + "k" * 32
CERTS_URL = "https://example-team.cloudflareaccess.com/cdn-cgi/access/certs"


@pytest.fixture
def client() -> TestClient:
    # No lifespan: it would validate the photo library and start workers.
    return TestClient(app)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned(header: dict[str, Any], claims: dict[str, Any]) -> str:
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"


def _alg_none(page: Any) -> str:
    return _unsigned({"alg": "none", "typ": "JWT", "kid": "test-kid-1"}, page.claims()) + "."


def _hs256_with_public_key(page: Any) -> str:
    """The classic confusion attack: HMAC keyed with the RSA public key PEM."""

    secret = page.private_key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    signing_input = _unsigned({"alg": "HS256", "typ": "JWT", "kid": "test-kid-1"}, page.claims())
    signature = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


def _other_key_signature(page: Any) -> str:
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return str(page.token(key=other))


def _now() -> int:
    return int(time.time())


# (case id, token builder or None for no header, logged reason)
DENIALS: list[tuple[str, Callable[[Any], str] | None, str]] = [
    ("missing_header", None, "missing_header"),
    ("garbage", lambda page: "not-a-jwt", "bad_header"),
    ("bad_signature", _other_key_signature, "bad_signature"),
    ("wrong_iss", lambda page: page.token(iss="https://other.cloudflareaccess.com"), "bad_issuer"),
    ("wrong_aud", lambda page: page.token(aud=["some-other-aud"]), "bad_audience"),
    ("expired", lambda page: page.token(exp=_now() - 61), "expired"),
    (
        "not_yet_valid",
        lambda page: page.token(nbf=_now() + 61, iat=_now() + 61),
        "not_yet_valid",
    ),
    ("unknown_kid", lambda page: page.token(kid="no-such-kid"), "unknown_kid"),
    ("alg_none", _alg_none, "bad_header"),
    ("hs256", _hs256_with_public_key, "bad_header"),
    (
        "email_not_allowed",
        lambda page: page.token(email="stranger@example.com"),
        "email_not_allowed",
    ),
    ("missing_email", lambda page: page.token(email=None), "missing_claim"),
]


def _comparable(response: Any) -> tuple[int, bytes, dict[str, str]]:
    headers = {name: value for name, value in response.headers.items() if name != "date"}
    return response.status_code, response.content, headers


@pytest.mark.parametrize(("case", "build", "reason"), DENIALS, ids=[d[0] for d in DENIALS])
def test_access_denied_cases_return_identical_403(
    admin_page: Any,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    case: str,
    build: Callable[[Any], str] | None,
    reason: str,
) -> None:
    reference = client.get("/admin/settings")  # no header at all
    assert reference.status_code == 403
    assert b"You don't have access to this page." in reference.content
    assert b"signed in" not in reference.content

    caplog.clear()
    caplog.set_level(logging.INFO, logger="frameflow.api.admin")
    headers = {} if build is None else {"Cf-Access-Jwt-Assertion": build(admin_page)}
    response = client.get("/admin/settings", headers=headers)

    assert _comparable(response) == _comparable(reference), case
    messages = [r.getMessage() for r in caplog.records if r.name == "frameflow.api.admin"]
    assert f"admin_access_denied: reason={reason} path=/admin/settings" in messages


def test_valid_token_allowed_email_gets_200(admin_page: Any, client: TestClient) -> None:
    response = client.get("/admin/settings", headers=admin_page.headers())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "operator@example.com" in response.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"email": "Operator@Example.COM"},
        {"aud": "aud-tag-" + "0" * 56},  # a plain string, not a list
        {"exp": "skew"},  # 59 s past exp is inside the 60 s leeway
        {"email": "second@example.com"},
    ],
    ids=["email_case", "aud_string", "skew_59s", "second_email"],
)
def test_valid_token_variants_get_200(
    admin_page: Any, client: TestClient, overrides: dict[str, Any]
) -> None:
    if overrides.get("exp") == "skew":
        overrides = {"exp": _now() - 59, "nbf": _now() - 600, "iat": _now() - 600}

    response = client.get("/admin/settings", headers=admin_page.headers(**overrides))

    assert response.status_code == 200


def test_admin_is_the_overview(admin_page: Any, client: TestClient) -> None:
    # AD1a redirected /admin to Settings; from AD1b it is the Overview page.
    response = client.get("/admin", headers=admin_page.headers(), follow_redirects=False)

    assert response.status_code == 200
    assert "<title>Overview · FrameFlow admin</title>" in response.text


@pytest.mark.parametrize(
    "path",
    ["/admin", "/admin/libraries", "/admin/libraries/default", "/admin/displays"],
)
def test_every_page_needs_a_valid_token(admin_page: Any, client: TestClient, path: str) -> None:
    assert client.get(path, follow_redirects=False).status_code == 403


def test_keys_are_fetched_lazily_once(admin_page: Any, client: TestClient) -> None:
    assert admin_page.fetches == 0
    client.get("/admin/settings", headers=admin_page.headers())
    client.get("/admin/settings", headers=admin_page.headers())

    assert admin_page.fetches == 1


# --- Key set: refresh, throttle, failure, concurrency -----------------------------------


def _key_set(page: Any) -> AccessKeySet:
    return AccessKeySet(CERTS_URL, fetch=page.fetch, clock=lambda: page.now)


def test_unknown_kid_refetches_at_most_once_per_minute(admin_page: Any) -> None:
    keys = _key_set(admin_page)

    for moment, fetches in ((0.0, 1), (30.0, 1), (59.0, 1), (60.0, 2), (61.0, 2)):
        admin_page.now = moment
        with pytest.raises(AccessDeniedError) as denied:
            keys.get("no-such-kid")
        assert denied.value.reason == "unknown_kid"
        assert admin_page.fetches == fetches, moment


def test_rotated_key_accepted_after_refresh(admin_page: Any) -> None:
    keys = _key_set(admin_page)
    keys.get("test-kid-1")
    admin_page.kids["rotated-kid"] = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    admin_page.now = 120.0

    assert keys.get("rotated-kid") is not None
    assert keys.get("test-kid-1") is not None
    assert admin_page.fetches == 2


def test_keys_older_than_an_hour_are_refetched(admin_page: Any) -> None:
    keys = _key_set(admin_page)
    keys.get("test-kid-1")
    admin_page.now = KEY_MAX_AGE_SECONDS - 1
    keys.get("test-kid-1")
    assert admin_page.fetches == 1

    admin_page.now = KEY_MAX_AGE_SECONDS
    keys.get("test-kid-1")
    assert admin_page.fetches == 2


def test_failed_refresh_keeps_the_old_keys(admin_page: Any) -> None:
    keys = _key_set(admin_page)
    keys.get("test-kid-1")
    admin_page.fail_fetch = True
    admin_page.now = KEY_MAX_AGE_SECONDS + 1

    assert keys.get("test-kid-1") is not None
    assert admin_page.fetches == 2


NO_USABLE_KEYS = {
    "empty": {"keys": []},
    "non_rsa": {"keys": [{"kty": "EC", "kid": "ec-kid", "crv": "P-256", "x": "AA", "y": "AA"}]},
}


@pytest.mark.parametrize("payload", NO_USABLE_KEYS.values(), ids=NO_USABLE_KEYS.keys())
def test_refresh_without_usable_keys_keeps_the_old_keys(
    admin_page: Any,
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
    payload: dict[str, Any],
) -> None:
    caplog.set_level(logging.INFO)
    serve_empty = False

    def fetch(url: str) -> bytes:
        if serve_empty:
            admin_page.fetches += 1
            return json.dumps(payload).encode()
        return bytes(admin_page.fetch(url))

    keys = AccessKeySet(CERTS_URL, fetch=fetch, clock=lambda: admin_page.now)
    app.dependency_overrides[get_access_key_set] = lambda: keys
    assert client.get("/admin/settings", headers=admin_page.headers()).status_code == 200

    serve_empty = True
    admin_page.now = KEY_MAX_AGE_SECONDS + 1  # stale: the next request refetches
    response = client.get("/admin/settings", headers=admin_page.headers())

    assert response.status_code == 200
    assert admin_page.fetches == 2
    assert "admin_access_keys: fetch failed (no keys)" in [r.getMessage() for r in caplog.records]
    # _fetched_at was not moved: still stale, so a request after the throttle refetches again.
    admin_page.now += 60
    assert client.get("/admin/settings", headers=admin_page.headers()).status_code == 200
    assert admin_page.fetches == 3


def test_key_fetch_failure_is_403_without_hang(
    admin_page: Any, client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    admin_page.fail_fetch = True

    started = time.monotonic()
    first = client.get("/admin/settings", headers=admin_page.headers())
    second = client.get("/admin/settings", headers=admin_page.headers())

    assert time.monotonic() - started < 5
    assert (first.status_code, second.status_code) == (403, 403)
    assert admin_page.fetches == 1  # the second request is inside the 60 s throttle
    messages = [record.getMessage() for record in caplog.records]
    assert "admin_access_keys: fetch failed (TimeoutError)" in messages
    assert any("reason=keys_unavailable" in message for message in messages)


def test_concurrent_unknown_kid_single_fetch(admin_page: Any) -> None:
    gate = threading.Event()
    original = admin_page.fetch

    def slow_fetch(url: str) -> bytes:
        gate.wait(timeout=2)
        return bytes(original(url))

    keys = AccessKeySet(CERTS_URL, fetch=slow_fetch, clock=lambda: admin_page.now)
    results: list[str] = []

    def worker() -> None:
        try:
            keys.get("test-kid-1")
            results.append("ok")
        except AccessDeniedError as denied:
            results.append(denied.reason)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    time.sleep(0.1)
    gate.set()
    for thread in threads:
        thread.join(timeout=5)

    assert admin_page.fetches == 1
    assert results == ["ok"] * 8


def test_parse_certs_keeps_rsa_keys_with_a_kid(admin_page: Any) -> None:
    document = json.loads(admin_page.fetch(CERTS_URL))
    document["keys"] += [
        {"kty": "EC", "kid": "ec", "crv": "P-256", "x": "AA", "y": "AA"},
        {**document["keys"][0], "kid": ""},
        "not a key",
    ]

    assert set(parse_certs(json.dumps(document).encode())) == {"test-kid-1"}


# --- Off switch: missing or malformed settings -------------------------------------------

SETTING_NAMES = ["FRAMEFLOW_ACCESS_TEAM_DOMAIN", "FRAMEFLOW_ACCESS_AUD", "FRAMEFLOW_ADMIN_EMAILS"]


def _clear_admin_caches() -> None:
    for cached in (get_settings, get_admin_page_settings, get_access_key_set):
        cached.cache_clear()


@pytest.mark.usefixtures("default_database")
@pytest.mark.parametrize("missing", [*SETTING_NAMES, "all"])
def test_admin_404_when_any_setting_missing(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    app.dependency_overrides.pop(get_access_key_set, None)
    for name in SETTING_NAMES if missing == "all" else [missing]:
        monkeypatch.setenv(name, "")
    _clear_admin_caches()
    unknown = client.get("/no-such-path")

    for path in ("/admin", "/admin/settings", "/admin/static/admin.css"):
        response = client.get(path, headers=admin_page.headers(), follow_redirects=False)
        assert _comparable(response) == _comparable(unknown), path
    assert admin_page.fetches == 0
    assert client.get("/health").status_code == 200


@pytest.mark.usefixtures("default_database")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FRAMEFLOW_ACCESS_TEAM_DOMAIN", "http://example-team.cloudflareaccess.com"),
        ("FRAMEFLOW_ACCESS_TEAM_DOMAIN", "https://example-team.cloudflareaccess.com/path"),
        ("FRAMEFLOW_ACCESS_TEAM_DOMAIN", "https://example-team.cloudflareaccess.com:8443"),
        ("FRAMEFLOW_ACCESS_AUD", "has spaces in it"),
        ("FRAMEFLOW_ADMIN_EMAILS", "operator@example.com, not-an-email"),
    ],
)
def test_malformed_setting_is_404_and_warns_without_the_value(
    admin_page: Any,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    value: str,
) -> None:
    monkeypatch.setenv(name, value)
    _clear_admin_caches()
    app.dependency_overrides.pop(get_access_key_set, None)
    caplog.set_level(logging.INFO, logger="frameflow.api")

    log_admin_page(get_settings())
    response = client.get("/admin/settings", headers=admin_page.headers())

    assert response.status_code == 404
    assert client.get("/health").status_code == 200
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert message.startswith("admin page: off (") and name in message
    assert value not in caplog.text


def test_missing_setting_logs_info(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api")
    log_admin_page(get_settings())

    [record] = [r for r in caplog.records if r.getMessage().startswith("admin page:")]
    assert record.levelno == logging.INFO
    assert record.getMessage() == (
        "admin page: off (FRAMEFLOW_ACCESS_TEAM_DOMAIN, FRAMEFLOW_ACCESS_AUD, "
        "FRAMEFLOW_ADMIN_EMAILS not set)"
    )


def test_on_logs_info_with_the_count_only(
    admin_page: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="frameflow.api")
    log_admin_page(get_settings())

    assert "admin page: on (2 allowed emails)" in caplog.text
    assert "operator@example.com" not in caplog.text


# --- Other credentials never open /admin --------------------------------------------------


@pytest.mark.parametrize("auth_disabled", ["true", "false"])
def test_bearer_or_display_token_never_opens_admin(
    admin_page: Any, client: TestClient, monkeypatch: pytest.MonkeyPatch, auth_disabled: str
) -> None:
    monkeypatch.setenv("FRAMEFLOW_AUTH_DISABLED", auth_disabled)
    monkeypatch.setenv("FRAMEFLOW_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("FRAMEFLOW_DISPLAY_TOKENS", f"kitchen={KITCHEN_TOKEN}")
    _clear_admin_caches()
    attempts: list[dict[str, Any]] = [
        {"headers": {"Authorization": f"Bearer {ADMIN_TOKEN}"}},
        {"headers": {"Authorization": f"Bearer {KITCHEN_TOKEN}"}},
        {"params": {"token": ADMIN_TOKEN}},
        {"params": {"token": KITCHEN_TOKEN}},
    ]

    for attempt in attempts:
        assert client.get("/admin/settings", **attempt).status_code == 403, attempt

    for name in SETTING_NAMES:
        monkeypatch.setenv(name, "")
    _clear_admin_caches()
    for attempt in attempts:
        assert client.get("/admin/settings", **attempt).status_code == 404, attempt


def _requirements(route: Any) -> set[str]:
    def walk(dependant: Any) -> set[str]:
        names: set[str] = set()
        for dependency in dependant.dependencies:
            name = getattr(dependency.call, "__name__", "")
            if name.startswith("require_"):
                names.add(name)
            names |= walk(dependency)
        return names

    return walk(route.dependant)


def test_route_dependency_map() -> None:
    """Every /admin route needs the Access identity, and a POST also the CSRF field (AD2b).

    No other route needs either.
    """

    posts = 0
    for context in iter_route_contexts(app.routes):
        path = str(context.path)
        if not hasattr(context.route, "dependant"):
            continue  # docs routes
        required = _requirements(context.route)
        if path == "/admin" or path.startswith("/admin/"):
            if "POST" in getattr(context.route, "methods", set()):
                posts += 1
                assert required == {"require_admin_identity", "require_csrf"}, path
            else:
                assert required == {"require_admin_identity"}, path
        else:
            assert "require_admin_identity" not in required, path
            assert "require_csrf" not in required, path
    assert posts == 8  # AD2b display actions (4), AD3a Add album (1), AD3b library actions (3)


# --- Response headers ---------------------------------------------------------------------

SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
    ),
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "x-content-type-options": "nosniff",
}


def test_security_headers_on_every_admin_response(
    admin_page: Any, admin_data: Any, client: TestClient
) -> None:
    good = admin_page.headers()
    cases = [
        ("/admin", good, 200, "no-store"),
        ("/admin/libraries", good, 200, "no-store"),
        ("/admin/libraries/default", good, 200, "no-store"),
        ("/admin/libraries/family", good, 200, "no-store"),
        ("/admin/libraries/no-such-library", good, 404, "no-store"),
        ("/admin/displays", good, 200, "no-store"),
        ("/admin/displays/hallway", good, 200, "no-store"),
        ("/admin/displays/no-such-display", good, 404, "no-store"),
        ("/admin/settings", good, 200, "no-store"),
        ("/admin/settings", {}, 403, "no-store"),
        ("/admin/no-such-page", good, 404, "no-store"),
        ("/admin/static/nope.css", good, 404, "no-store"),
        ("/admin/static/admin.css", good, 200, "private, max-age=604800"),
        ("/admin/static/fonts/nunito-wght.ttf", good, 200, "private, max-age=604800"),
    ]
    for path, headers, status, cache in cases:
        response = client.get(path, headers=headers, follow_redirects=False)
        assert response.status_code == status, path
        for name, value in SECURITY_HEADERS.items():
            assert response.headers.get(name) == value, (path, name)
        assert response.headers["cache-control"] == cache, path


def test_no_admin_headers_outside_admin_or_when_off(admin_page: Any, client: TestClient) -> None:
    assert "content-security-policy" not in client.get("/health").headers
    assert "content-security-policy" not in client.get("/administrator").headers
