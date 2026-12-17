# SPDX-License-Identifier: Apache-2.0
"""FRAMEFLOW_ACCESS_TEAM_DOMAIN, FRAMEFLOW_ACCESS_AUD, FRAMEFLOW_ADMIN_EMAILS (ADR-0015)."""

import pytest
from pydantic import SecretStr

from frameflow.config import Settings, admin_page_settings, validate_settings

pytestmark = pytest.mark.unit

TEAM = "https://example-team.cloudflareaccess.com"
AUD = "aud-tag-" + "0" * 56
EMAILS = "Operator@Example.com, second@example.com,"


def _settings(team: str = TEAM, aud: str = AUD, emails: str = EMAILS) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        access_team_domain=SecretStr(team),
        access_aud=SecretStr(aud),
        admin_emails=SecretStr(emails),
    )


def test_valid_settings_turn_the_page_on() -> None:
    decision = admin_page_settings(_settings(team=TEAM + "/"))

    assert decision.settings is not None
    assert decision.settings.issuer == TEAM
    assert decision.settings.certs_url == TEAM + "/cdn-cgi/access/certs"
    assert decision.settings.audience == AUD
    assert decision.settings.emails == frozenset({"operator@example.com", "second@example.com"})
    assert decision.reason == "2 allowed emails"
    assert not decision.malformed


def test_parsed_settings_repr_hides_values() -> None:
    settings = admin_page_settings(_settings()).settings

    assert AUD not in repr(settings)
    assert "example" not in repr(settings)


@pytest.mark.parametrize("blank", ["team", "aud", "emails"])
def test_missing_setting_turns_the_page_off(blank: str) -> None:
    decision = admin_page_settings(_settings(**{blank: "  "}))

    assert decision.settings is None
    assert not decision.malformed
    assert decision.reason.endswith(" not set")


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("team", "http://example-team.cloudflareaccess.com", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("team", "example-team.cloudflareaccess.com", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("team", "https://example-team.cloudflareaccess.com/x", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("team", "https://user@example-team.cloudflareaccess.com", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("team", "https://example-team.cloudflareaccess.com?q=1", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("team", "https://example-team.cloudflareaccess.com:99999", "FRAMEFLOW_ACCESS_TEAM_DOMAIN"),
        ("aud", "has spaces", "FRAMEFLOW_ACCESS_AUD"),
        ("aud", "x" * 257, "FRAMEFLOW_ACCESS_AUD"),
        ("emails", "not-an-email", "FRAMEFLOW_ADMIN_EMAILS"),
        ("emails", "a@example.com b@example.com", "FRAMEFLOW_ADMIN_EMAILS"),
        ("emails", ",,", "FRAMEFLOW_ADMIN_EMAILS"),
    ],
)
def test_malformed_setting_turns_the_page_off_naming_only_the_setting(
    field: str, value: str, named: str
) -> None:
    decision = admin_page_settings(_settings(**{field: value}))

    assert decision.settings is None
    assert decision.malformed
    assert named in decision.reason
    assert value not in decision.reason


def test_admin_settings_never_fail_startup(tmp_path: object) -> None:
    settings = _settings(team="http://wrong")
    settings.photo_library = str(tmp_path)
    settings.generated_path = str(tmp_path) + "-generated"

    validate_settings(settings)  # no ConfigurationError
