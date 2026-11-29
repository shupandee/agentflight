"""Run diff on the server: GET /v1/runs/{a}/diff/{b}, /ui/diff and the pair panel."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy import text as sql_text

import agentflight
from agentflight import attributes as A
from agentflight.diff import Pair, diff_runs
from agentflight.server import create_app, service
from agentflight.server.models import Event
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


def spans(
    run_id: str,
    results: list[str],
    *,
    name: str = "agent",
    open_run: bool = False,
    first: int = 2,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [
        {
            "trace_id": run_id,
            "span_id": sid(1),
            "name": f"run:{name}",
            "start_time_ns": 1_000,
            "end_time_ns": None if open_run else 9_000_000,
            "status": "ok",
            "attributes": {A.KIND: A.RUN, A.RUN_NAME: name},
        }
    ]
    for i, result in enumerate(results):
        out.append(
            {
                "trace_id": run_id,
                "span_id": sid(i + first),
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
    """Whole-run diffs on a server thread by default, so tests can patch the service
    layer; ``test_diff_runs_in_worker_processes`` covers the worker processes."""
    settings.setdefault("api_key", TEST_KEY)
    settings.setdefault("diff_processes", False)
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
        assert resp.json()["detail"] == (
            "head run has 4 spans; the server's diff limit is 3 spans per run "
            "(AGENTFLIGHT_MAX_DIFF_SPANS)"
        )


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
        with c.app.state.sessions() as session:  # type: ignore[attr-defined]
            measured = stored(session, HEAD)
        assert resp.json()["detail"] == (
            f"head run holds {measured:,} characters of stored JSON (attribute, span event "
            "and status message text as stored, keys and quotes included); the server's "
            "diff limit is 5,000 characters per run (AGENTFLIGHT_MAX_DIFF_CHARS)"
        )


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


def test_viewer_run_list_compare_links(ui: TestClient) -> None:
    ingest(ui, BASE, ["a"])
    ingest(ui, HEAD, ["b"])
    page = ui.get("/ui")
    for run_id in (BASE, HEAD):
        assert f'href="/ui?base={run_id}"' in page.text  # "Use as base"
    picked = ui.get("/ui", params={"base": BASE})
    assert "Comparing: base run" in picked.text
    assert f'href="/ui/diff?base={BASE}&amp;head={HEAD}"' in picked.text  # "Compare as head"
    assert f'href="/ui/diff?base={BASE}&amp;head={BASE}"' not in picked.text
    # what the link opens
    assert ui.get("/ui/diff", params={"base": BASE, "head": HEAD}).status_code == 200


def test_viewer_base_pick_survives_paging_and_filtering(
    ui: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentflight.server.viewer import routes

    monkeypatch.setattr(routes, "RUNS_PAGE", 2)
    ids = [format(n, "032x") for n in range(1, 6)]
    for run_id in ids:
        ingest(ui, run_id, ["x"])
    first = ui.get("/ui", params={"base": ids[0]})
    assert f"base={ids[0]}&amp;offset=2" in first.text  # the pager keeps the pick
    second = ui.get("/ui", params={"base": ids[0], "offset": "2"})
    assert "Comparing: base run" in second.text
    assert f'href="/ui/diff?base={ids[0]}&amp;head=' in second.text
    assert f'<input type="hidden" name="base" value="{ids[0]}">' in second.text
    # the htmx table swap (filters) keeps it too
    table = ui.get(
        "/ui/runs", params={"base": ids[0], "name": "agent"}, headers={"HX-Request": "true"}
    )
    assert "Comparing: base run" in table.text and f"base={ids[0]}" in table.text
    # Clear drops only the pick
    assert 'href="/ui?offset=2">Clear</a>' in second.text
    bad = ui.get("/ui", params={"base": "<script>"})
    assert bad.status_code == 200 and "must be a 32-character run id" in bad.text
    assert "<script>" not in bad.text


def test_viewer_diff_form_is_get(ui: TestClient) -> None:
    ingest(ui, BASE, ["a"])
    ingest(ui, HEAD, ["b"])
    form = ui.get("/ui/diff")
    assert '<form class="compare-form" method="get" action="/ui/diff">' in form.text
    assert 'method="post"' not in form.text.replace('action="/ui/logout"', "")
    # the URL it submits to is the shareable result, and nothing is stored
    before = ui.get("/v1/runs").json()["total"]
    shared = ui.get(f"/ui/diff?base={BASE}&head={HEAD}")
    assert shared.status_code == 200 and "set-cookie" not in shared.headers
    assert ui.get("/v1/runs").json()["total"] == before
    for method in ("post", "put", "delete"):
        assert getattr(ui, method)(f"/ui/diff?base={BASE}&head={HEAD}").status_code == 405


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
            busy = c.get(f"/ui/diff?base={BASE}&head={HEAD}")
            assert busy.status_code == 429 and busy.headers["Retry-After"] == "2"
            assert "Busy" in busy.text
            # the pair panel takes no slot
            panel = c.get(
                f"/ui/diff/pair?base={BASE}&head={HEAD}&b={sid(2)}&h={sid(2)}",
                headers={"HX-Request": "true"},
            )
            assert panel.status_code == 200 and "<html" not in panel.text
        big = c.get(f"/ui/diff?base={BASE}&head={HEAD}")
        assert big.status_code == 413 and "Too large to compare" in big.text
        assert "keys and quotes included" not in big.text  # a span limit message
        assert "AGENTFLIGHT_MAX_DIFF_SPANS" in big.text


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


# --- review follow-ups: char counting, unfinished runs, same run, pair panel ------------


def _expected_chars(c: TestClient, run_id: str) -> tuple[int, int]:
    """(characters, UTF-8 bytes) of the stored JSON text the limit counts, from the rows."""
    chars = nbytes = 0
    with c.app.state.sessions() as session:  # type: ignore[attr-defined]
        for e in session.query(Event).filter(Event.run_id == run_id):
            for text in (
                json.dumps(e.attributes, ensure_ascii=False),
                json.dumps(e.span_events, ensure_ascii=False),
                e.status_message or "",
            ):
                chars += len(text)
                nbytes += len(text.encode())
    return chars, nbytes


def test_diff_char_limit_counts_characters_not_bytes(engine: Engine) -> None:
    """The same run gives the same count on SQLite and Postgres (CI runs this on both):
    characters of the stored JSON text, so multibyte UTF-8 counts once per character."""
    text = "é€😀 κείμενο 漢字 " * 400 + 'quote " backslash \\ newline \n tab \t'
    with make(engine) as c:
        ingest(c, BASE, [text, "plain ascii"])
        ingest(c, HEAD, ["short"])
        chars, nbytes = _expected_chars(c, BASE)
        assert nbytes > chars + 4_000  # really multibyte
        with c.app.state.sessions() as session:  # type: ignore[attr-defined]
            assert service.stored_chars(session, BASE) == chars
            raw = (
                session.execute(
                    sql_text("SELECT CAST(attributes AS TEXT) FROM events WHERE run_id = :r"),
                    {"r": BASE},
                )
                .scalars()
                .all()
            )
            assert any("é€😀" in t for t in raw)  # stored as characters, not \u escapes
    for limit, code in ((chars, 200), (chars - 1, 413), (nbytes - 1, 200)):
        with make(engine, max_diff_chars=limit) as c:
            resp = c.get(f"/v1/runs/{HEAD}/diff/{BASE}")
            assert resp.status_code == code, (limit, chars, nbytes)
            if code == 413:
                assert "base run holds" not in resp.json()["detail"]
                assert (
                    f"head run holds {chars:,} characters of stored JSON" in resp.json()["detail"]
                )


def test_diff_marks_unfinished_runs(ui: TestClient) -> None:
    ingest(ui, BASE, ["a"])
    resp = ui.post("/v1/spans", json={"spans": spans(HEAD, ["b"], open_run=True)})
    assert resp.status_code == 202
    doc = ui.get(f"/v1/runs/{BASE}/diff/{HEAD}").json()
    assert doc["unfinished"] == {"head": "running"}
    assert any(w.startswith("head run is still running") for w in doc["warnings"])
    page = ui.get(f"/ui/diff?base={BASE}&head={HEAD}")
    assert "Head run is still running" in page.text
    finished = ui.get(f"/v1/runs/{BASE}/diff/{BASE}").json()
    assert finished["unfinished"] == {}


def test_diff_same_run_answers_without_loading_payloads(
    redacting_ui: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = redacting_ui
    ingest(c, BASE, [f"token {CANARY}", "two", "three"])

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("not on the same-run path")

    monkeypatch.setattr(service, "stored_chars", boom)
    monkeypatch.setattr(service.diff, "diff_runs", boom)
    monkeypatch.setattr(service, "get_run", boom)  # only span ids and names are read
    doc = c.get(f"/v1/runs/{BASE}/diff/{BASE}").json()
    assert doc["status"] == "same" and doc["pairing"] == "same_run"  # redacted value too
    assert len(doc["pairs"]) == 4 and {p["status"] for p in doc["pairs"]} == {"same"}
    assert [p["depth"] for p in doc["pairs"]] == [0, 1, 1, 1]
    page = c.get(f"/ui/diff?base={BASE}&head={BASE}")
    assert "Base and head are the same run" in page.text
    panel = c.get(f"/ui/diff/pair?base={BASE}&head={BASE}&b={sid(2)}&h={sid(2)}")
    assert panel.status_code == 200 and CANARY not in panel.text and "same" in panel.text


def _comparable(p: dict[str, Any]) -> dict[str, Any]:
    whole_run_only = ("match", "depth", "subtree_size", "replay_step", "replay_source")
    return {k: v for k, v in p.items() if k not in whole_run_only}


def test_pair_panel_matches_whole_run_diff_without_it(
    redacting_ui: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import asdict

    c = redacting_ui
    ingest(c, BASE, ["alpha\nbeta", f"key {CANARY}", "same"])
    ingest(c, HEAD, ["alpha\ngamma", "key PLAIN", "same"])
    for run_id, kind, n in ((BASE, A.DECISION, 20), (HEAD, A.STATE, 21)):
        extra = {
            "trace_id": run_id,
            "span_id": sid(n),
            "parent_span_id": sid(1),
            "name": f"{kind}:extra",
            "start_time_ns": 50_000,
            "end_time_ns": 60_000,
            "status": "ok",
            "attributes": {A.KIND: kind},
        }
        assert c.post("/v1/spans", json={"spans": [extra]}).status_code == 202
    whole = c.get(f"/v1/runs/{BASE}/diff/{HEAD}").json()
    statuses = {p["status"] for p in whole["pairs"]}
    assert {"changed", "unknown", "same", "added", "removed"} <= statuses

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the panel must not run a whole-run diff")

    monkeypatch.setattr(service, "diff_stored_runs", boom)
    monkeypatch.setattr(service.diff, "diff_runs", boom)
    settings = c.app.state.settings  # type: ignore[attr-defined]
    with c.app.state.diff_gate.slot(), c.app.state.diff_gate.slot():  # type: ignore[attr-defined]
        for p in whole["pairs"]:
            with c.app.state.sessions() as session:  # type: ignore[attr-defined]
                from agentflight.server import diffing

                one: Pair = service.diff_stored_pair(
                    session,
                    BASE,
                    HEAD,
                    p["base_span_id"],
                    p["head_span_id"],
                    diffing.options(settings),
                )
            assert _comparable(json.loads(json.dumps(asdict(one)))) == _comparable(p)
            resp = c.get(
                "/ui/diff/pair",
                params={
                    "base": BASE,
                    "head": HEAD,
                    "b": p["base_span_id"] or "",
                    "h": p["head_span_id"] or "",
                },
                headers={"HX-Request": "true"},
            )
            assert resp.status_code == 200
            assert CANARY not in resp.text and "PLAIN" not in resp.text


def test_pair_panel_404_when_a_span_is_not_in_its_run(ui: TestClient) -> None:
    ingest(ui, BASE, ["a"])  # spans 1, 2
    resp = ui.post("/v1/spans", json={"spans": spans(HEAD, ["b"], first=3)})  # spans 1, 3
    assert resp.status_code == 202
    ok = ui.get(f"/ui/diff/pair?base={BASE}&head={HEAD}&b={sid(2)}&h={sid(3)}")
    assert ok.status_code == 200
    for b, h in ((sid(3), sid(3)), (sid(2), sid(2)), (sid(3), ""), ("", sid(2))):
        resp = ui.get(f"/ui/diff/pair?base={BASE}&head={HEAD}&b={b}&h={h}")
        assert resp.status_code == 404, (b, h)
        assert "That pair doesn" in resp.text
    unknown_run = ui.get(f"/ui/diff/pair?base={'d' * 32}&head={HEAD}&b={sid(2)}&h={sid(3)}")
    assert unknown_run.status_code == 404 and "That run doesn" in unknown_run.text


def test_diff_runs_in_worker_processes(engine: Engine, tmp_path: Path) -> None:
    """The default: whole-run diffs run in worker processes, not on the server's GIL.
    On CI's Postgres run this uses Postgres; otherwise a SQLite file."""
    import os

    from agentflight.server.db import make_engine
    from agentflight.server.models import Base

    if engine.url.get_backend_name() == "sqlite":
        engine = make_engine(f"sqlite:///{tmp_path / 'diff.db'}")
        Base.metadata.create_all(engine)
    with make(engine, diff_processes=True, max_diff_spans=4) as c:
        runner = c.app.state.diff_runner  # type: ignore[attr-defined]
        assert runner.mode == "process"
        ingest(c, BASE, ["alpha\nbeta", "same"])
        ingest(c, HEAD, ["alpha\ngamma", "same"])
        ingest(c, "d" * 32, ["a", "b", "c", "d"])  # 5 spans: over the limit
        got = c.get(f"/v1/runs/{BASE}/diff/{HEAD}")
        assert got.status_code == 200
        docs = [c.get(f"/v1/runs/{r}").json() for r in (BASE, HEAD)]
        assert got.json() == json.loads(json.dumps(diff_runs(docs[0], docs[1]).to_dict()))
        pids = {p.pid for p in runner._pool._processes.values()}
        assert pids and os.getpid() not in pids
        # errors raised in the worker come back as the same HTTP answers
        assert c.get(f"/v1/runs/{BASE}/diff/{'e' * 32}").status_code == 404
        assert c.get(f"/v1/runs/{BASE}/diff/{'d' * 32}").status_code == 413
        # a worker that dies (e.g. killed out of memory) is a 503, and the next diff works
        for p in runner._pool._processes.values():
            p.kill()
        died = c.get(f"/v1/runs/{BASE}/diff/{HEAD}")
        assert died.status_code == 503 and "exited before finishing" in died.json()["detail"]
        assert c.get(f"/v1/runs/{BASE}/diff/{HEAD}").status_code == 200
    assert runner._pool is None  # closed with the app


def test_diff_concurrency_limit_is_per_server_process(engine: Engine) -> None:
    """Two app instances (two server workers) each allow AGENTFLIGHT_MAX_CONCURRENT_DIFFS."""
    with make(engine, max_concurrent_diffs=1) as one, make(engine, max_concurrent_diffs=1) as two:
        ingest(one, BASE, ["a"])
        ingest(one, HEAD, ["b"])
        with one.app.state.diff_gate.slot():  # type: ignore[attr-defined]
            assert one.get(f"/v1/runs/{BASE}/diff/{HEAD}").status_code == 429
            assert two.get(f"/v1/runs/{BASE}/diff/{HEAD}").status_code == 200
