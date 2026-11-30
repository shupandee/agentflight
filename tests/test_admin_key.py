"""AGENTFLIGHT_ADMIN_API_KEY: the server's all-permission key, and AGENTFLIGHT_API_KEY's fallback.

AGENTFLIGHT_API_KEY is also the key SDK clients send. On a machine running a client and the
server, the server inherits it; with AGENTFLIGHT_ADMIN_API_KEY set, the server ignores it.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from agentflight.server import create_app
from agentflight.server.settings import Permission, Settings
from agentflight.server.viewer.session import COOKIE_NAME

ADMIN_KEY = "admin-key-0123456789abcdef0123456789abcdef"
CLIENT_KEY = "client-ingest-key-0123456789abcdef01234567"
READ_KEY = "read-key-0123456789abcdef0123456789abcdef"
RUN_A, RUN_B = "a" * 32, "b" * 32
SAME_ORIGIN = {"Origin": "http://testserver"}
FIXTURE = Path(__file__).parent / "fixtures" / "bundle-v1.jsonl"
NOTICE_ENV = (
    "AGENTFLIGHT_ADMIN_API_KEY",
    "AGENTFLIGHT_API_KEY",
    "AGENTFLIGHT_API_KEYS",
    "AGENTFLIGHT_AUTH_DISABLED",
    "AGENTFLIGHT_SESSION_SECRET",
)


def _span(run_id: str) -> dict[str, object]:
    return {
        "trace_id": run_id,
        "span_id": "1" * 16,
        "name": "run:s",
        "start_time_ns": 1,
        "end_time_ns": 2,
        "status": "ok",
        "attributes": {"agentflight.kind": "run", "agentflight.run.name": "s"},
    }


def _auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in NOTICE_ENV:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _app(engine: Engine, caplog: pytest.LogCaptureFixture) -> TestClient:
    caplog.set_level(logging.INFO, logger="agentflight")
    return TestClient(create_app(engine), follow_redirects=False)


def _notices(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [
        (r.levelno, r.getMessage())
        for r in caplog.records
        if r.name == "agentflight" and "API_KEY" in r.getMessage()
    ]


def _statuses(c: TestClient, key: str) -> dict[str, int]:
    """Status of one request per endpoint family, made with ``key``."""
    h = _auth(key)
    bundle = FIXTURE.read_bytes()
    login = c.post("/ui/login", data={"key": key}, headers=SAME_ORIGIN)
    return {
        "ingest": c.post("/v1/spans", json={"spans": [_span(RUN_B)]}, headers=h).status_code,
        "otlp": c.post(
            "/v1/traces",
            content=b"{}",
            headers={**h, "Content-Type": "application/json"},
        ).status_code,
        "list": c.get("/v1/runs", headers=h).status_code,
        "read": c.get(f"/v1/runs/{RUN_A}", headers=h).status_code,
        "event": c.get(f"/v1/runs/{RUN_A}/events/{'1' * 16}", headers=h).status_code,
        "diff": c.get(f"/v1/runs/{RUN_A}/diff/{RUN_A}", headers=h).status_code,
        "export_run": c.get(f"/v1/runs/{RUN_A}/export", headers=h).status_code,
        "export": c.get("/v1/export", headers=h).status_code,
        "import": c.post(
            "/v1/import?dry_run=true",
            content=bundle,
            headers={**h, "Content-Type": "application/x-ndjson"},
        ).status_code,
        "delete": c.delete(f"/v1/runs/{RUN_A}", headers=h).status_code,
        "viewer_login": login.status_code,
    }


def _seed(c: TestClient, key: str) -> None:
    resp = c.post("/v1/spans", json={"spans": [_span(RUN_A)]}, headers=_auth(key))
    assert resp.status_code == 202, resp.text


FULL = {
    "ingest": 202,
    "otlp": 200,
    "list": 200,
    "read": 200,
    "event": 200,
    "diff": 200,
    "export_run": 200,
    "export": 200,
    "import": 200,
    "delete": 204,
    "viewer_login": 303,
}


def test_both_set_old_key_gets_nothing_anywhere(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEY", CLIENT_KEY)  # not in AGENTFLIGHT_API_KEYS
    c = _app(engine, caplog)
    _seed(c, ADMIN_KEY)
    refused = _statuses(c, CLIENT_KEY)
    assert all(code in (401, 403) for code in refused.values()), refused
    assert refused["viewer_login"] == 401 and COOKIE_NAME not in c.cookies
    assert _statuses(c, ADMIN_KEY) == FULL
    assert _notices(caplog) == [
        (
            logging.INFO,
            "AGENTFLIGHT_API_KEY is ignored by the server because AGENTFLIGHT_ADMIN_API_KEY is "
            "set (it grants no permissions here; list it in AGENTFLIGHT_API_KEYS if the server "
            "should accept it)",
        )
    ]
    assert CLIENT_KEY not in caplog.text and ADMIN_KEY not in caplog.text


def test_both_set_skips_the_old_keys_checks(env: pytest.MonkeyPatch) -> None:
    """The ignored key isn't validated at all: not its length, not the duplicate check."""
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEY", "short")
    s = Settings.from_env()
    s.validate()
    assert s.api_keys == {ADMIN_KEY: frozenset(Permission)}
    assert "short" not in repr(s)


def test_only_old_key_stays_all_permission_with_a_deprecation_warning(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setenv("AGENTFLIGHT_API_KEY", ADMIN_KEY)
    c = _app(engine, caplog)
    _seed(c, ADMIN_KEY)
    assert _statuses(c, ADMIN_KEY) == FULL
    notices = _notices(caplog)
    assert len(notices) == 1 and notices[0][0] == logging.WARNING
    message = notices[0][1]
    assert message.startswith(
        "AGENTFLIGHT_API_KEY as the server's all-permission key is deprecated; set "
        "AGENTFLIGHT_ADMIN_API_KEY instead"
    )
    assert ADMIN_KEY not in caplog.text


def test_only_new_key_is_all_permission_without_notices(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    c = _app(engine, caplog)
    _seed(c, ADMIN_KEY)
    assert _statuses(c, ADMIN_KEY) == FULL
    assert _notices(caplog) == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_old_key_repeated_in_scoped_keys_without_new_key_explains_the_overlap(
    engine: Engine, env: pytest.MonkeyPatch
) -> None:
    env.setenv("AGENTFLIGHT_API_KEY", CLIENT_KEY)
    env.setenv("AGENTFLIGHT_API_KEYS", f"{CLIENT_KEY}:ingest")
    with pytest.raises(RuntimeError) as err:
        create_app(engine)
    message = str(err.value)
    assert message.startswith("AGENTFLIGHT_API_KEYS repeats AGENTFLIGHT_API_KEY. ")
    assert "client and the server on one machine share it" in message
    assert "Set AGENTFLIGHT_ADMIN_API_KEY" in message
    assert CLIENT_KEY not in message


def test_old_key_repeated_in_scoped_keys_with_new_key_starts_scoped(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The single-machine case: the client's ingest key is in the environment and scoped."""
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEY", CLIENT_KEY)
    env.setenv("AGENTFLIGHT_API_KEYS", f"{CLIENT_KEY}:ingest,{READ_KEY}:read")
    c = _app(engine, caplog)
    _seed(c, ADMIN_KEY)
    client = _statuses(c, CLIENT_KEY)
    assert client.pop("ingest") == 202 and client.pop("otlp") == 200
    assert client.pop("viewer_login") == 401  # valid key, but no read permission
    assert set(client.values()) == {403}, client  # valid, not all-permission
    assert _statuses(c, ADMIN_KEY) == FULL
    assert [level for level, _ in _notices(caplog)] == [logging.INFO]


def test_new_key_repeated_in_scoped_keys_is_rejected(
    engine: Engine, env: pytest.MonkeyPatch
) -> None:
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEYS", f"{ADMIN_KEY}:read")
    with pytest.raises(RuntimeError) as err:
        create_app(engine)
    message = str(err.value)
    assert message.startswith("AGENTFLIGHT_API_KEYS repeats AGENTFLIGHT_ADMIN_API_KEY")
    assert ADMIN_KEY not in message


def test_new_key_repeated_with_old_key_also_set_is_still_rejected(
    engine: Engine, env: pytest.MonkeyPatch
) -> None:
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEY", CLIENT_KEY)
    env.setenv("AGENTFLIGHT_API_KEYS", f"{CLIENT_KEY}:ingest,{ADMIN_KEY}:read")
    with pytest.raises(RuntimeError, match="repeats AGENTFLIGHT_ADMIN_API_KEY"):
        create_app(engine)


def test_short_new_key_is_named_in_the_error(env: pytest.MonkeyPatch) -> None:
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", "tiny")
    with pytest.raises(RuntimeError, match="AGENTFLIGHT_ADMIN_API_KEY is shorter than 32") as err:
        Settings.from_env().validate()
    assert "tiny" not in str(err.value)


def test_no_key_names_the_new_setting(engine: Engine, env: pytest.MonkeyPatch) -> None:
    with pytest.raises(RuntimeError, match="needs AGENTFLIGHT_ADMIN_API_KEY"):
        create_app(engine)


@pytest.mark.parametrize("keep_old", [False, True])
def test_viewer_session_survives_moving_the_key_to_the_new_name(
    engine: Engine,
    env: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    keep_old: bool,
) -> None:
    """Sessions are signed from key values (no AGENTFLIGHT_SESSION_SECRET), not names."""
    env.setenv("AGENTFLIGHT_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEYS", f"{READ_KEY}:read")
    before = _app(engine, caplog)
    _seed(before, ADMIN_KEY)
    tokens = {}
    for key in (ADMIN_KEY, READ_KEY):
        resp = before.post("/ui/login", data={"key": key}, headers=SAME_ORIGIN)
        assert resp.status_code == 303
        tokens[key] = resp.cookies[COOKIE_NAME]

    # Restart with the same value under the new name (optionally leaving the old one set,
    # as on a machine where a client still reads it).
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    if not keep_old:
        env.delenv("AGENTFLIGHT_API_KEY")
    after = _app(engine, caplog)
    for key, token in tokens.items():
        after.cookies.clear()
        after.cookies.set(COOKIE_NAME, token, path="/ui")
        assert after.get("/ui").status_code == 200, key
        assert after.get(f"/ui/runs/{RUN_A}").status_code == 200, key


def test_viewer_session_ends_when_the_new_key_has_another_value(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setenv("AGENTFLIGHT_API_KEY", ADMIN_KEY)
    before = _app(engine, caplog)
    token = before.post("/ui/login", data={"key": ADMIN_KEY}, headers=SAME_ORIGIN).cookies[
        COOKIE_NAME
    ]
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", "other-admin-key-0123456789abcdef0123456789")
    after = _app(engine, caplog)
    after.cookies.set(COOKIE_NAME, token, path="/ui")
    assert after.get("/ui").status_code == 303


def test_code_set_key_logs_nothing(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="agentflight")
    create_app(engine, Settings(api_key=ADMIN_KEY))
    assert _notices(caplog) == []


def test_compose_passes_empty_values_for_unset_host_variables(
    engine: Engine, env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """docker-compose.yml passes ${VAR:-}: an empty variable counts as unset."""
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", "")
    env.setenv("AGENTFLIGHT_API_KEY", ADMIN_KEY)
    c = _app(engine, caplog)
    _seed(c, ADMIN_KEY)
    assert [level for level, _ in _notices(caplog)] == [logging.WARNING]
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", ADMIN_KEY)
    env.setenv("AGENTFLIGHT_API_KEY", "")
    caplog.clear()
    _app(engine, caplog)
    assert _notices(caplog) == []
    env.setenv("AGENTFLIGHT_ADMIN_API_KEY", "")
    with pytest.raises(RuntimeError, match="needs AGENTFLIGHT_ADMIN_API_KEY"):
        create_app(engine)
