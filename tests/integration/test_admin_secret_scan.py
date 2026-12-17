# SPDX-License-Identifier: Apache-2.0
"""No token, key, link or JWT in any /admin response or log line (ADR-0015, AD1a).

AD1b extends the route list when the Overview, Libraries and Displays pages land.
"""

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from frameflow.api.app import app, log_admin_page
from frameflow.api.dependencies import get_settings

pytestmark = pytest.mark.integration

SECRETS = {
    "FRAMEFLOW_ADMIN_TOKEN": "synthetic-admin-token-" + "a" * 32,
    "FRAMEFLOW_DISPLAY_TOKENS": "kitchen=synthetic-kitchen-" + "k" * 32,
    "FRAMEFLOW_LINK_KEY": "synthetic-link-key-" + "l" * 32,
}
ROUTES = ["/admin", "/admin/settings", "/admin/static/admin.css", "/admin/no-such-page"]


def test_admin_responses_and_logs_never_contain_secrets(
    admin_page: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for name, value in SECRETS.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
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
    assert [r.status_code for r in responses[:2]] == [303, 200]

    forbidden = [
        *SECRETS.values(),
        "synthetic-kitchen-" + "k" * 32,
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
