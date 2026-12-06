"""Tests for centralized logging utilities."""

from __future__ import annotations

import logging

import pytest
from pytest import MonkeyPatch

from frameflow.infrastructure import logging as frameflow_logging


def reset_logging_state() -> None:
    """Reset logging module state for isolated tests."""

    frameflow_logging._LOGGING_CONFIGURED = False

    root_logger = logging.getLogger()
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)


def test_get_logger_returns_logger() -> None:
    reset_logging_state()

    logger = frameflow_logging.get_logger("frameflow.test")

    assert isinstance(logger, logging.Logger)
    assert logger.name == "frameflow.test"


def test_configure_logging_is_idempotent() -> None:
    reset_logging_state()

    frameflow_logging.configure_logging()
    frameflow_logging.configure_logging()

    root_logger = logging.getLogger()

    assert len(root_logger.handlers) == 1


def test_configure_logging_uses_default_info_level(
    monkeypatch: MonkeyPatch,
) -> None:
    reset_logging_state()
    monkeypatch.delenv("FRAMEFLOW_LOG_LEVEL", raising=False)

    frameflow_logging.configure_logging()

    assert logging.getLogger().level == logging.INFO


def test_configure_logging_uses_environment_log_level(
    monkeypatch: MonkeyPatch,
) -> None:
    reset_logging_state()
    monkeypatch.setenv("FRAMEFLOW_LOG_LEVEL", "DEBUG")

    frameflow_logging.configure_logging()

    assert logging.getLogger().level == logging.DEBUG


def _uvicorn_access_record(path: str) -> logging.LogRecord:
    """Build a record the way uvicorn's httptools and h11 protocols log a request."""

    return logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("203.0.113.9:5000", "GET", path, "1.1", 200),
        exc_info=None,
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            "/displays/k/photo.jpg?token=SECRET123&f=.jpg",
            "/displays/k/photo.jpg?token=REDACTED&f=.jpg",
        ),
        (
            "/displays/k/photo.jpg?f=.jpg&TOKEN=SECRET123",
            "/displays/k/photo.jpg?f=.jpg&TOKEN=REDACTED",
        ),
        ("/displays/k/photo.jpg?token=", "/displays/k/photo.jpg?token=REDACTED"),
        ("/photos/next?client_id=x", "/photos/next?client_id=x"),
        ("/photos/next?mytoken=keep", "/photos/next?mytoken=keep"),
        ("/health", "/health"),
    ],
)
def test_redact_token_filter_rewrites_uvicorn_access_records(path: str, expected: str) -> None:
    record = _uvicorn_access_record(path)

    assert frameflow_logging.RedactTokenFilter().filter(record) is True

    message = record.getMessage()
    assert "SECRET123" not in message
    assert message == f'203.0.113.9:5000 - "GET {expected} HTTP/1.1" 200'


@pytest.mark.unit
def test_configure_logging_attaches_redaction_to_uvicorn_access_once() -> None:
    reset_logging_state()
    access_logger = logging.getLogger("uvicorn.access")

    frameflow_logging.configure_logging()
    frameflow_logging.install_access_log_redaction()

    filters = [
        f for f in access_logger.filters if isinstance(f, frameflow_logging.RedactTokenFilter)
    ]
    assert len(filters) == 1


SECRET = "LINKTOKENSYNTH-0123456789abcdef"  # noqa: S105 - synthetic


@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"bad key {SECRET} here", "bad key <redacted> here"),
        ("bad key LINKTOKENSYNTH%2B01 here", "bad key <redacted> here"),
        ("bad key LINKTOKENSYNTH+01 here", "bad key <redacted> here"),
        (f"see https://x.icloud.com/a?k={SECRET}&t=1 now", "see <redacted-url> now"),
        ("get https://cvws.icloud-content.com/B/SIGNED/${f} now", "get <redacted-url> now"),
        ("plain https://x.icloud.com/a/b stays", "plain https://x.icloud.com/a/b stays"),
        (
            "x.icloud.com/a?publicAccessAuthToken=abc&b=1",
            "x.icloud.com/a?publicAccessAuthToken=REDACTED&b=1",
        ),
        ("/a?sharing_url_key=abc", "/a?sharing_url_key=REDACTED"),
        ("/a?token=abc", "/a?token=REDACTED"),
        ("short abc stays", "short abc stays"),
    ],
    ids=[
        "known secret",
        "percent-encoded",
        "plus-encoded",
        "URL with query",
        "signed URL template",
        "URL without query",
        "auth token param",
        "share key param",
        "token param",
        "short secret ignored",
    ],
)
def test_redact_secrets(text: str, expected: str) -> None:
    secrets = [SECRET, "LINKTOKENSYNTH+01", "abc", None]

    assert frameflow_logging.redact_secrets(text, secrets) == expected


@pytest.mark.unit
def test_redact_secrets_handles_a_secret_inside_a_url() -> None:
    text = f"https://x.icloud.com/?sharing_url_key={SECRET}&publicAccessAuthToken=ANONTOKENSYNTH01"

    redacted = frameflow_logging.redact_secrets(text, [SECRET, "ANONTOKENSYNTH01"])

    assert "SYNTH" not in redacted
