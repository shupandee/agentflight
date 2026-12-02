"""Log line format of ``agentflight-server serve``: every line starts with the local time
(ISO 8601, milliseconds and UTC offset), so a client-side timeout or error can be matched
to the server's access and error lines. ``AGENTFLIGHT_LOG_TIMESTAMPS=false`` keeps
uvicorn's and Python's default formats, without a time."""

from __future__ import annotations

import copy
import logging
import os
from datetime import datetime
from typing import Any

import uvicorn.config
import uvicorn.logging

ENV = "AGENTFLIGHT_LOG_TIMESTAMPS"
_FALSE = ("0", "false", "no", "off")


def timestamps_enabled() -> bool:
    return os.environ.get(ENV, "true").strip().lower() not in _FALSE


def _iso(record: logging.LogRecord) -> str:
    # e.g. 2026-12-01T13:20:05.123+05:30: the server's local time with its offset
    return datetime.fromtimestamp(record.created).astimezone().isoformat(timespec="milliseconds")


class PlainFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return _iso(record)


class DefaultFormatter(uvicorn.logging.DefaultFormatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return _iso(record)


class AccessFormatter(uvicorn.logging.AccessFormatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return _iso(record)


def uvicorn_log_config() -> dict[str, Any]:
    """uvicorn's own logging config with the time in front of every line (or unchanged)."""
    config = copy.deepcopy(uvicorn.config.LOGGING_CONFIG)
    if timestamps_enabled():
        for name, cls in (("default", DefaultFormatter), ("access", AccessFormatter)):
            formatter = config["formatters"][name]
            formatter["()"] = f"{cls.__module__}.{cls.__qualname__}"
            formatter["fmt"] = "%(asctime)s " + formatter["fmt"]
    return config


def configure_root() -> None:
    """The format of AgentFlight's own lines (``agentflight`` loggers, through the root
    handler): ``<time> LEVEL:name:message``, Python's default with the time in front."""
    if not timestamps_enabled():
        return
    formatter = PlainFormatter("%(asctime)s %(levelname)s:%(name)s:%(message)s")
    for handler in logging.getLogger().handlers:
        handler.setFormatter(formatter)
