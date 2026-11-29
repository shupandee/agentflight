"""Run diff on the server: GET /v1/runs/{a}/diff/{b}, /ui/diff and the pair panel."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

import agentflight
from agentflight import attributes as A
from agentflight.diff import diff_runs
from agentflight.server import create_app, service
from agentflight.server.settings import Settings, parse_api_keys
from agentflight.server.viewer.routes import CONTENT_SECURITY_POLICY
from tests.conftest import TEST_KEY
from tests.test_redaction import CANARY, POLICY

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


# --- viewer -----------------------------------------------------------------------------


@agentflight.tool
def lookup(query: str) -> str:
    return f"result for {query}"


def test_viewer_compare_with_source_link_on_replay(ui: TestClient) -> None:
    agentflight.configure(
        exporter=agentflight.AgentFlightExporter("http://testserver", client=ui), batch=False
    )
    try:
        with agentflight.run("weather") as source:
            lookup("paris")
        agentflight.flush()
        recording = agentflight.Recording.from_run(ui.get(f"/v1/runs/{source.run_id}").json())
        with agentflight.replay(recording), agentflight.run("weather") as replayed:
            lookup("paris")
        agentflight.flush()
    finally:
        agentflight.shutdown()
    page = ui.get(f"/ui/runs/{replayed.run_id}")
    link = f'href="/ui/diff?base={source.run_id}&amp;head={replayed.run_id}"'
    assert link in page.text and "Compare with source run" in page.text
    diff = ui.get(f"/ui/diff?base={source.run_id}&head={replayed.run_id}")
    assert diff.status_code == 200
    assert "Compare runs" in diff.text and "replay" in diff.text
    # a run that is not a replay has no compare link
    assert "Compare with source run" not in ui.get(f"/ui/runs/{source.run_id}").text


def test_viewer_diff_page_renders_redacted_as_not_comparable(redacting_ui: TestClient) -> None:
    c = redacting_ui
    ingest(c, BASE, [f"token {CANARY}"])
    ingest(c, HEAD, ["token PLAINVALUE"])
    page = c.get(f"/ui/diff?base={BASE}&head={HEAD}")
    assert page.status_code == 200
    assert "ds-not_comparable" in page.text and "not comparable" in page.text
    assert "some values couldn't be compared" in page.text
    assert CANARY not in page.text and "PLAINVALUE" not in page.text
    panel = c.get(
        "/ui/diff/pair",
        params={"base": BASE, "head": HEAD, "b": sid(2), "h": sid(2)},
        headers={"HX-Request": "true"},
    )
    assert panel.status_code == 200 and "<html" not in panel.text
    assert "redacted on base" in panel.text and "neither value is shown" in panel.text
    # both values withheld: neither the secret nor the other side's plain value
    assert CANARY not in panel.text and "PLAINVALUE" not in panel.text


def test_viewer_run_list_compare_form(ui: TestClient) -> None:
    ingest(ui, BASE, ["a"])
    ingest(ui, HEAD, ["b"])
    page = ui.get("/ui")
    assert '<form class="compare-pick" method="get" action="/ui/diff">' in page.text
    for run_id in (BASE, HEAD):
        assert f'name="base" value="{run_id}"' in page.text
        assert f'name="head" value="{run_id}"' in page.text
    # what the form submits
    assert ui.get("/ui/diff", params={"base": BASE, "head": HEAD}).status_code == 200


def test_viewer_diff_form_without_ids(ui: TestClient) -> None:
    for params in ({}, {"base": BASE}, {"head": HEAD}):
        page = ui.get("/ui/diff", params=params)
        assert page.status_code == 200 and 'action="/ui/diff"' in page.text
    assert f'name="head" value="{HEAD}"' in ui.get("/ui/diff", params={"head": HEAD}).text


@pytest.mark.parametrize("bad", [*BAD_IDS, "d" * 32])
def test_viewer_diff_404_for_malformed_or_unknown_ids(ui: TestClient, bad: str) -> None:
    ingest(ui, BASE, ["a"])
    for query in (f"base={bad}&head={BASE}", f"base={BASE}&head={bad}"):
        page = ui.get(f"/ui/diff?{query}")
        assert page.status_code == 404, query
        assert "That run doesn" in page.text
        panel = ui.get(f"/ui/diff/pair?{query}&b={sid(2)}&h={sid(2)}")
        assert panel.status_code == 404, query


@pytest.mark.parametrize(
    ("b", "h"),
    [("", ""), ("zz", ""), (sid(2) + "0", sid(2)), ("%3Cscript%3E", ""), (sid(99), sid(99))],
)
def test_viewer_diff_pair_404_for_bad_or_unknown_span_ids(ui: TestClient, b: str, h: str) -> None:
    ingest(ui, BASE, ["a"])
    ingest(ui, HEAD, ["b"])
    resp = ui.get(f"/ui/diff/pair?base={BASE}&head={HEAD}&b={b}&h={h}")
    assert resp.status_code == 404
    assert "<script>" not in resp.text


def test_viewer_diff_page_escapes_recorded_text(ui: TestClient) -> None:
    ingest(ui, BASE, [f"before {XSS}"], name=XSS)
    ingest(ui, HEAD, [f"after {XSS}\n{XSS}"], name=XSS)
    page = ui.get(f"/ui/diff?base={BASE}&head={HEAD}")
    panel = ui.get(
        f"/ui/diff/pair?base={BASE}&head={HEAD}&b={sid(2)}&h={sid(2)}",
        headers={"HX-Request": "true"},
    )
    full = ui.get(f"/ui/diff/pair?base={BASE}&head={HEAD}&b={sid(2)}&h={sid(2)}")
    assert page.status_code == panel.status_code == full.status_code == 200
    assert "&lt;script&gt;alert(" in page.text  # the run name
    assert "&lt;script&gt;alert(" in panel.text and "textdiff" in panel.text
    for resp in (page, panel, full):
        assert "<script>alert" not in resp.text and "<img src=x" not in resp.text
        assert ' style="' not in resp.text  # CSP: no inline style
        assert resp.headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
        assert resp.headers["Cache-Control"] == "no-store"


def test_viewer_diff_busy_and_too_large(engine: Engine) -> None:
    with make(
        engine, api_key=None, auth_disabled=True, max_concurrent_diffs=1, max_diff_spans=2
    ) as c:
        ingest(c, BASE, ["a"])
        ingest(c, HEAD, ["a", "b"])
        gate = c.app.state.diff_gate  # type: ignore[attr-defined]
        with gate.slot():
            busy = c.get(f"/ui/diff?base={BASE}&head={BASE}")
            assert busy.status_code == 429 and busy.headers["Retry-After"] == "2"
            assert "Busy" in busy.text
            panel = c.get(
                f"/ui/diff/pair?base={BASE}&head={BASE}&b={sid(2)}&h={sid(2)}",
                headers={"HX-Request": "true"},
            )
            assert panel.status_code == 429 and "<html" not in panel.text
        big = c.get(f"/ui/diff?base={BASE}&head={HEAD}")
        assert big.status_code == 413 and "Too large to compare" in big.text


def test_viewer_diff_needs_a_session(engine: Engine) -> None:
    with make(engine) as c:
        ingest(c, BASE, ["a"])
        resp = TestClient(c.app, follow_redirects=False).get(f"/ui/diff?base={BASE}&head={BASE}")
        assert resp.status_code == 303 and resp.headers["location"] == "/ui/login"


def test_recording_diff_matches_server(api: TestClient) -> None:
    ingest(api, BASE, ["one"])
    ingest(api, HEAD, ["two"])
    base, head = (
        agentflight.Recording.from_run(api.get(f"/v1/runs/{r}").json()) for r in (BASE, HEAD)
    )
    local = json.loads(json.dumps(base.diff(head).to_dict()))
    assert local == api.get(f"/v1/runs/{BASE}/diff/{HEAD}").json()
    assert base.diff(base).status == "same"
