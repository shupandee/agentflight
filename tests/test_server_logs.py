"""``agentflight-server serve`` puts the local time in front of every log line."""

from __future__ import annotations

import logging
import re

import pytest

from agentflight.server import logs

ISO = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}"


def _record(name: str = "agentflight", msg: str = "hello") -> logging.LogRecord:
    return logging.LogRecord(name, logging.WARNING, __file__, 1, msg, None, None)


def test_access_and_error_lines_start_with_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(logs.ENV, raising=False)
    config = logs.uvicorn_log_config()
    for name, cls in (("default", logs.DefaultFormatter), ("access", logs.AccessFormatter)):
        assert config["formatters"][name]["fmt"].startswith("%(asctime)s ")
        assert config["formatters"][name]["()"] == f"agentflight.server.logs.{cls.__name__}"
    fmt = config["formatters"]["default"]["fmt"]
    line = logs.DefaultFormatter(fmt, use_colors=False).format(_record("uvicorn.error"))
    assert re.fullmatch(ISO + r" WARNING:  hello", line), line
    access = logs.AccessFormatter(config["formatters"]["access"]["fmt"], use_colors=False)
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:5", "POST", "/v1/spans", "1.1", 503),
        None,
    )
    assert re.fullmatch(
        ISO + r' INFO:     127\.0\.0\.1:5 - "POST /v1/spans HTTP/1\.1" 503 Service Unavailable',
        access.format(rec).rstrip(),
    )


def test_timestamps_can_be_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import uvicorn.config

    monkeypatch.setenv(logs.ENV, "false")
    assert logs.uvicorn_log_config() == uvicorn.config.LOGGING_CONFIG
    root = logging.getLogger()
    handler = logging.StreamHandler()
    root.addHandler(handler)
    try:
        logs.configure_root()
        assert handler.formatter is None  # Python's default format, unchanged
    finally:
        root.removeHandler(handler)


def test_agentflight_lines_start_with_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(logs.ENV, raising=False)
    root = logging.getLogger()
    handler = logging.StreamHandler()
    root.addHandler(handler)
    try:
        logs.configure_root()
        assert handler.formatter is not None
        line = handler.formatter.format(_record())
        assert re.fullmatch(ISO + r" WARNING:agentflight:hello", line), line
    finally:
        root.removeHandler(handler)
