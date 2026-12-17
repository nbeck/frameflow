# SPDX-License-Identifier: Apache-2.0
"""No token, key, link or JWT in any /admin response or log line (ADR-0015, AD1).

Every page is scanned with a seeded database: a reference library with a stored (fake)
encrypted link, a table display with a token digest, and an environment display with history.
"""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_LINK_ENC, ADMIN_TABLE_TOKEN
from frameflow.api.app import app, log_admin_page
from frameflow.api.dependencies import get_auth_config, get_settings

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
