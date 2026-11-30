"""Centralized logging utilities for FrameFlow."""

from __future__ import annotations

import logging
import os
import re
import sys

_LOGGING_CONFIGURED = False
_DEFAULT_LOG_LEVEL = "INFO"
_LOG_LEVEL_ENV_VAR = "FRAMEFLOW_LOG_LEVEL"

# uvicorn's access logger logs the request path with its query string (ADR-0011).
_ACCESS_LOGGER_NAME = "uvicorn.access"
_TOKEN_QUERY_VALUE = re.compile(r"([?&]token=)[^&#\s\"]*", re.IGNORECASE)


def redact_tokens(text: str) -> str:
    """Replace the value of every token query parameter in text with REDACTED."""

    return _TOKEN_QUERY_VALUE.sub(r"\1REDACTED", text)


class RedactTokenFilter(logging.Filter):
    """Redact token query parameters from uvicorn access log records.

    uvicorn logs '%s - "%s %s HTTP/%s" %d' with the path and query string as args[2].
    Every string argument and the message itself are redacted, in case the format changes.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_tokens(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(
                redact_tokens(arg) if isinstance(arg, str) else arg for arg in record.args
            )
        return True


def configure_logging() -> None:
    """Configure application logging once."""

    global _LOGGING_CONFIGURED

    if _LOGGING_CONFIGURED:
        return

    log_level_name = os.getenv(_LOG_LEVEL_ENV_VAR, _DEFAULT_LOG_LEVEL).upper()
    log_level = getattr(logging, log_level_name, logging.INFO)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="timestamp=%(asctime)s level=%(levelname)s logger=%(name)s message=%(message)s",
        ),
    )

    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)
    root_logger.addHandler(handler)

    install_access_log_redaction()

    _LOGGING_CONFIGURED = True


def install_access_log_redaction() -> None:
    """Attach RedactTokenFilter to uvicorn's access logger once.

    uvicorn configures its loggers before importing the app, so a filter added here (at app
    import) is not replaced. Filters on a logger apply to every handler it has.
    """

    access_logger = logging.getLogger(_ACCESS_LOGGER_NAME)
    if not any(isinstance(f, RedactTokenFilter) for f in access_logger.filters):
        access_logger.addFilter(RedactTokenFilter())


def get_logger(name: str) -> logging.Logger:
    """Return a configured logger."""

    configure_logging()
    return logging.getLogger(name)
