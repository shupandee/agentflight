"""Run diff on the server: GET /v1/runs/{a}/diff/{b}, /ui/diff and the pair panel."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from agentflight import attributes as A
from agentflight.diff import diff_runs
from agentflight.server import create_app, service
from agentflight.server.settings import Settings, parse_api_keys
from tests.conftest import TEST_KEY
from tests.test_redaction import POLICY

XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'
READ_KEY = "reader-key-0123456789abcdef0123456789"
INGEST_KEY = "ingest-key-0123456789abcdef0123456789"
BAD_IDS = [
    "nope",
    "A" * 32,  # upper case is not how ids are stored
    "a" * 31,
    "a" * 33,
    "g" * 32,
    "a" * 32 + "%0A",
    "%00" + "a" * 29,
    "..%2F..%2Fetc",
    "%E2%80%AE" + "a" * 29,
    "a" * 300,
]


def sid(n: int) -> str:
    return format(n, "016x")


def spans(run_id: str, results: list[str], *, name: str = "agent") -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {
            "trace_id": run_id,
            "span_id": sid(1),
            "name": f"run:{name}",
            "start_time_ns": 1_000,
            "end_time_ns": 9_000_000,
            "status": "ok",
            "attributes": {A.KIND: A.RUN, A.RUN_NAME: name},
        }
    ]
    for i, result in enumerate(results):
        out.append(
            {
                "trace_id": run_id,
                "span_id": sid(i + 2),
                "parent_span_id": sid(1),
                "name": "tool:search",
                "start_time_ns": 2_000 + i * 1_000,
                "end_time_ns": 2_500 + i * 1_000,
                "status": "ok",
                "attributes": {
                    A.KIND: A.TOOL,
                    A.TOOL_NAME: "search",
                    A.TOOL_ARGS: json.dumps({"q": f"query {i}"}),
                    A.TOOL_RESULT: result,
                },
            }
        )
    return out


def ingest(c: TestClient, run_id: str, results: list[str], **kw: Any) -> str:
    resp = c.post("/v1/spans", json={"spans": spans(run_id, results, **kw)})
    assert resp.status_code == 202, resp.text
    return run_id


BASE = "b" * 32
HEAD = "c" * 32


def make(engine: Engine, **settings: Any) -> TestClient:
    settings.setdefault("api_key", TEST_KEY)
    app = create_app(engine, Settings(**settings))
    headers = {} if settings.get("auth_disabled") else {"Authorization": f"Bearer {TEST_KEY}"}
    return TestClient(app, headers=headers, follow_redirects=False)


@pytest.fixture
def api(engine: Engine) -> Iterator[TestClient]:
    with make(engine) as c:
        yield c


@pytest.fixture
def ui(engine: Engine) -> Iterator[TestClient]:
    with make(engine, api_key=None, auth_disabled=True) as c:
        yield c


@pytest.fixture
def redacting_ui(engine: Engine, tmp_path: Path) -> Iterator[TestClient]:
    path = tmp_path / "redaction.toml"
    path.write_text(POLICY)
    with make(engine, api_key=None, auth_disabled=True, redaction_file=str(path)) as c:
        yield c


# --- API --------------------------------------------------------------------------------


def test_diff_endpoint_requires_read(engine: Engine) -> None:
    keys = parse_api_keys(f"{READ_KEY}:read,{INGEST_KEY}:ingest")
    with TestClient(create_app(engine, Settings(scoped_keys=keys))) as c:
        auth = {"Authorization": f"Bearer {INGEST_KEY}"}
        c.post("/v1/spans", json={"spans": spans(BASE, ["a"])}, headers=auth)
        c.post("/v1/spans", json={"spans": spans(HEAD, ["b"])}, headers=auth)
        url = f"/v1/runs/{BASE}/diff/{HEAD}"
        assert c.get(url).status_code == 401
        assert c.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert c.get(url, headers=auth).status_code == 403
        ok = c.get(url, headers={"Authorization": f"Bearer {READ_KEY}"})
        assert ok.status_code == 200 and ok.json()["status"] == "different"


def test_diff_endpoint_404_for_missing_run(api: TestClient) -> None:
    ingest(api, BASE, ["a"])
    missing = "d" * 32
    for url in (f"/v1/runs/{BASE}/diff/{missing}", f"/v1/runs/{missing}/diff/{BASE}"):
        resp = api.get(url)
        assert resp.status_code == 404 and resp.json()["detail"].endswith("run not found")


@pytest.mark.parametrize("bad", BAD_IDS)
def test_diff_endpoint_404_for_malformed_run_ids(api: TestClient, bad: str) -> None:
    ingest(api, BASE, ["a"])
    for url in (f"/v1/runs/{bad}/diff/{BASE}", f"/v1/runs/{BASE}/diff/{bad}"):
        assert api.get(url).status_code == 404, url


def test_diff_endpoint_413_over_max_diff_spans(engine: Engine) -> None:
    with make(engine, max_diff_spans=3) as c:
        ingest(c, BASE, ["a", "b"])  # 3 spans: at the limit
        ingest(c, HEAD, ["a", "b", "c"])  # 4 spans
        assert c.get(f"/v1/runs/{BASE}/diff/{BASE}").status_code == 200
        resp = c.get(f"/v1/runs/{BASE}/diff/{HEAD}")
        assert resp.status_code == 413
        assert "head run has 4 spans; the diff limit is 3" in resp.json()["detail"]


def test_diff_endpoint_413_over_max_diff_chars_before_loading_payloads(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with make(engine, max_diff_chars=5_000) as c:
        ingest(c, BASE, ["x" * 100])
        ingest(c, HEAD, ["x" * 6_000])
        stored = service.stored_chars
        with c.app.state.sessions() as session:  # type: ignore[attr-defined]
            from agentflight.diff import stored_size

            for run_id in (BASE, HEAD):
                detail = service.get_run(session, run_id)
                assert detail is not None
                assert stored(session, run_id) >= stored_size(detail.model_dump())

        def no_loading(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("payloads loaded before the limit check")

        monkeypatch.setattr(service, "get_run", no_loading)
        resp = c.get(f"/v1/runs/{BASE}/diff/{HEAD}")
        assert resp.status_code == 413
        assert "head run holds" in resp.json()["detail"]
        assert "the diff limit is 5000" in resp.json()["detail"]


def test_diff_endpoint_concurrency_limit_returns_429(engine: Engine) -> None:
    with make(engine, max_concurrent_diffs=1) as c:
        ingest(c, BASE, ["a"])
        ingest(c, HEAD, ["b"])
        gate = c.app.state.diff_gate  # type: ignore[attr-defined]
        with gate.slot():  # one diff in progress
            busy = c.get(f"/v1/runs/{BASE}/diff/{HEAD}")
            assert busy.status_code == 429
            assert busy.headers["Retry-After"] == "2"
            assert "already in progress" in busy.json()["detail"]
            # a bad id is still a 404, not "busy"
            assert c.get(f"/v1/runs/nope/diff/{HEAD}").status_code == 404
        assert c.get(f"/v1/runs/{BASE}/diff/{HEAD}").status_code == 200
        # errors give the slot back
        assert c.get(f"/v1/runs/{BASE}/diff/{'d' * 32}").status_code == 404
        assert c.get(f"/v1/runs/{BASE}/diff/{HEAD}").status_code == 200


def test_diff_endpoint_matches_pure_function(api: TestClient) -> None:
    ingest(api, BASE, ["alpha\nbeta", "same"])
    ingest(api, HEAD, ["alpha\ngamma", "same", "extra"])
    got = api.get(f"/v1/runs/{BASE}/diff/{HEAD}")
    assert got.status_code == 200
    docs = [api.get(f"/v1/runs/{r}").json() for r in (BASE, HEAD)]
    expected = json.loads(json.dumps(diff_runs(docs[0], docs[1]).to_dict()))
    assert got.json() == expected
    assert got.json()["counts"]["changed"] == 1 and got.json()["counts"]["added"] == 1
    no_text = api.get(f"/v1/runs/{BASE}/diff/{HEAD}", params={"payload_diffs": "false"}).json()
    changes = [c for p in no_text["pairs"] for c in p["changes"]]
    assert changes and all(c["text_diff"] is None for c in changes)


def test_server_diff_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLIGHT_API_KEY", TEST_KEY)
    monkeypatch.setenv("AGENTFLIGHT_MAX_DIFF_SPANS", "500")
    monkeypatch.setenv("AGENTFLIGHT_MAX_DIFF_CHARS", "1048576")
    monkeypatch.setenv("AGENTFLIGHT_MAX_CONCURRENT_DIFFS", "4")
    s = Settings.from_env()
    assert (s.max_diff_spans, s.max_diff_chars, s.max_concurrent_diffs) == (500, 1048576, 4)
    for name in ("MAX_DIFF_SPANS", "MAX_DIFF_CHARS", "MAX_CONCURRENT_DIFFS"):
        monkeypatch.setenv(f"AGENTFLIGHT_{name}", "0")
        with pytest.raises(RuntimeError, match=f"AGENTFLIGHT_{name} must be positive"):
            Settings.from_env().validate()
        monkeypatch.setenv(f"AGENTFLIGHT_{name}", "3")
