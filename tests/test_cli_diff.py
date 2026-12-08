"""The ``agentflight diff`` client command and ``Recording.diff``."""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

import agentflight
from agentflight import bundle_runs, cli
from tests.conftest import TEST_KEY
from tests.test_diff_server import BASE, HEAD, ingest, make, sid, spans
from tests.test_redaction import CANARY, POLICY

SAME = "e" * 32


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 retries wait in tests only where a test records the waits."""
    monkeypatch.setattr(cli, "_sleep", lambda seconds: None)


@pytest.fixture
def server(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """A redacting server; the CLI's HTTP client is pointed at it."""
    policy = tmp_path / "redaction.toml"
    policy.write_text(POLICY)
    with make(engine, redaction_file=str(policy)) as c:
        seen: list[dict[str, Any]] = []

        def client(endpoint: str, api_key: str | None) -> httpx.Client:
            seen.append({"endpoint": endpoint, "api_key": api_key})
            headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
            return TestClient(c.app, headers=headers)

        monkeypatch.setattr(cli, "_client", client)
        monkeypatch.setenv("AGENTFLIGHT_API_KEY", TEST_KEY)
        c.seen = seen  # type: ignore[attr-defined]
        yield c


def run_cli(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(["diff", *args])
    out, err = capsys.readouterr()
    return code, out, err


def three_runs(c: TestClient) -> None:
    ingest(c, BASE, ["alpha"])
    ingest(c, HEAD, ["beta"])
    ingest(c, SAME, ["alpha"])


def test_cli_diff_exit_codes(server: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    three_runs(server)
    redacted, plain = "1" * 32, "2" * 32
    ingest(server, redacted, [f"key {CANARY}"])
    ingest(server, plain, ["key PLAIN"])
    assert run_cli(capsys, BASE, SAME)[0] == 0
    code, out, _ = run_cli(capsys, BASE, HEAD)
    assert code == 1
    assert f"{BASE} → {HEAD}: different (1 changed" in out
    assert "changed        tool tool:search: agentflight.tool.result (differs)" in out
    code, out, _ = run_cli(capsys, redacted, plain)
    assert code == 3 and "not comparable" in out
    assert CANARY not in out and "PLAIN" not in out
    # errors: 2, with a message and nothing on stdout
    code, out, err = run_cli(capsys, BASE, "d" * 32)
    assert (code, out) == (2, "") and "diff: HTTP 404: head run not found" in err
    code, out, err = run_cli(capsys, BASE, "not-a-run-or-file.json")
    assert code == 2 and "no such file, and not a run id" in err
    # argparse usage errors are 2 as well
    with pytest.raises(SystemExit) as exc:
        cli.main(["diff", BASE])
    assert exc.value.code == 2
    # the endpoint and key come from the environment
    assert server.seen[-1]["endpoint"] == cli.DEFAULT_ENDPOINT  # type: ignore[attr-defined]
    assert server.seen[-1]["api_key"] == TEST_KEY  # type: ignore[attr-defined]


def test_cli_diff_strict_fails_on_unknown(
    server: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    redacted, plain = "1" * 32, "2" * 32
    ingest(server, redacted, [f"key {CANARY}"])
    ingest(server, plain, ["key PLAIN"])
    ingest(server, SAME, ["key PLAIN"])
    assert run_cli(capsys, "--strict", redacted, plain)[0] == 1
    assert run_cli(capsys, redacted, plain)[0] == 3
    assert run_cli(capsys, "--strict", plain, SAME)[0] == 0


def test_cli_diff_accepts_saved_recordings(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    paths = {}
    for run_id in (BASE, HEAD):
        recording = agentflight.Recording.from_run(server.get(f"/v1/runs/{run_id}").json())
        paths[run_id] = tmp_path / f"{run_id[:4]}.json"
        recording.save(paths[run_id])
    online = run_cli(capsys, "--json", BASE, HEAD)
    offline = run_cli(
        capsys, "--json", "--endpoint", "http://127.0.0.1:9", str(paths[BASE]), str(paths[HEAD])
    )
    assert online[0] == offline[0] == 1
    assert json.loads(online[1]) == json.loads(offline[1])
    # a saved run against a stored one
    mixed = run_cli(capsys, "--json", str(paths[BASE]), SAME)
    assert mixed[0] == 0 and json.loads(mixed[1])["head_id"] == SAME
    # not a run document
    bad = tmp_path / "bad.json"
    bad.write_text('{"hello": 1}')
    code, _, err = run_cli(capsys, str(bad), str(paths[HEAD]))
    assert code == 2 and "not a run document" in err
    bad.write_text("{not json")
    assert run_cli(capsys, str(bad), str(paths[HEAD]))[0] == 2


def test_cli_diff_no_payloads_and_json(
    server: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    three_runs(server)
    code, out, _ = run_cli(capsys, "--json", "--no-payloads", BASE, HEAD)
    doc = json.loads(out)
    assert code == 1 and doc["status"] == "different"
    assert all(c["text_diff"] is None for p in doc["pairs"] for c in p["changes"])
    code, out, _ = run_cli(capsys, "--json", BASE, HEAD)
    assert any(c["text_diff"] for p in json.loads(out)["pairs"] for c in p["changes"])


def test_cli_diff_server_limits_and_busy_exit_2(
    engine: Engine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with make(engine, max_diff_spans=2, max_concurrent_diffs=1) as c:
        ingest(c, BASE, ["a"])
        ingest(c, HEAD, ["a", "b"])
        monkeypatch.setattr(
            cli, "_client", lambda e, k: TestClient(c.app, headers={"Authorization": f"Bearer {k}"})
        )
        code, _, err = run_cli(capsys, "--api-key", TEST_KEY, BASE, HEAD)
        assert code == 2 and "HTTP 413" in err and "diff limit is 2" in err
        with c.app.state.diff_gate.slot():  # type: ignore[attr-defined]
            code, _, err = run_cli(capsys, "--api-key", TEST_KEY, BASE, BASE)
        assert code == 2 and "server busy" in err and "retry in 2 seconds" in err
        code, _, err = run_cli(capsys, "--api-key", "wrong-key", BASE, BASE)
        assert code == 2 and "not authorized" in err


def test_cli_diff_unreachable_server_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run_cli(capsys, "--endpoint", "http://127.0.0.1:9", BASE, HEAD)
    assert code == 2 and "can't reach http://127.0.0.1:9" in err


def test_cli_entry_point_is_installed() -> None:
    from importlib.metadata import entry_points

    (ep,) = [e for e in entry_points(group="console_scripts") if e.name == "agentflight"]
    assert ep.value == "agentflight.cli:main"


def test_recording_diff(server: TestClient) -> None:
    three_runs(server)
    base, head, same = (
        agentflight.Recording.from_run(server.get(f"/v1/runs/{r}").json())
        for r in (BASE, HEAD, SAME)
    )
    result = base.diff(head)
    assert (result.base_id, result.head_id, result.status) == (BASE, HEAD, "different")
    assert result.exit_code() == 1 and base.diff(same).exit_code() == 0
    pair = next(p for p in result.pairs if p.base_span_id == sid(2))
    assert pair.status == "changed"
    with pytest.raises(agentflight.diff.DiffTooLarge):
        base.diff(head, agentflight.diff.DiffOptions(max_spans=1))


# --- review follow-ups ------------------------------------------------------------------


def _mock(monkeypatch: pytest.MonkeyPatch, answers: list[httpx.Response]) -> list[str]:
    """Point the CLI at a fake server answering ``answers`` in order; returns the paths."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return answers.pop(0)

    monkeypatch.setattr(
        cli,
        "_client",
        lambda e, k: httpx.Client(base_url=e, transport=httpx.MockTransport(handler)),
    )
    return seen


def _doc(status: str) -> dict[str, Any]:
    return {"base_id": BASE, "head_id": HEAD, "status": status, "counts": {}, "pairs": []}


def test_cli_diff_retries_429_honouring_retry_after(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    waits: list[float] = []
    monkeypatch.setattr(cli, "_sleep", waits.append)
    busy = {"detail": "2 run diff(s) already in progress"}
    seen = _mock(
        monkeypatch,
        [
            httpx.Response(429, json=busy, headers={"Retry-After": "1"}),
            httpx.Response(429, json=busy, headers={"Retry-After": "999"}),
            httpx.Response(200, json=_doc("different")),
        ],
    )
    code, out, err = run_cli(capsys, BASE, HEAD)
    assert code == 1 and waits == [1.0, cli.MAX_RETRY_WAIT]
    assert len(seen) == 3 and err.count("server busy; retrying") == 2
    # still busy after the retries: an error (2), never "different" (1)
    waits.clear()
    _mock(monkeypatch, [httpx.Response(429, json=busy, headers={"Retry-After": "2"})] * 4)
    code, out, err = run_cli(capsys, "--retries", "3", BASE, HEAD)
    assert (code, out) == (2, "") and waits == [2.0, 2.0, 2.0]
    assert "server still busy with other diffs" in err
    _mock(monkeypatch, [httpx.Response(429, json=busy)])
    assert run_cli(capsys, "--retries", "0", BASE, HEAD)[0] == 2


def test_cli_diff_413_exits_2_and_points_at_the_local_route(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    detail = "head run holds 40,000,000 characters of stored JSON (...)"
    _mock(monkeypatch, [httpx.Response(413, json={"detail": detail})])
    code, out, err = run_cli(capsys, BASE, HEAD)
    assert (code, out) == (2, "")
    assert detail in err
    assert f"agentflight diff --local {BASE} {HEAD}" in err
    assert "agentflight diff base.json head.json" in err


def test_cli_diff_unknown_endpoint_404_is_not_run_not_found(
    server: TestClient, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # What a server without the endpoint answers: FastAPI's 404 for an unmatched path...
    assert server.get("/v1/no/such/route").json() == {"detail": "Not Found"}
    # ...while AgentFlight's own 404s name the run.
    assert server.get(f"/v1/runs/{BASE}/diff/{HEAD}").json() == {"detail": "base run not found"}
    _mock(monkeypatch, [httpx.Response(404, json={"detail": "Not Found"})])
    code, _, err = run_cli(capsys, BASE, HEAD)
    assert code == 2
    assert "has no route for /v1/runs/" in err and "probably older than this client" in err
    assert "run not found" not in err
    _mock(monkeypatch, [httpx.Response(404, json={"detail": "head run not found"})])
    code, _, err = run_cli(capsys, BASE, HEAD)
    assert code == 2 and "head run not found" in err and "no route" not in err


def test_cli_diff_same_result_via_server_and_saved_files(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    redacted, plain = "1" * 32, "2" * 32
    ingest(server, redacted, [f"key {CANARY}", "x"])
    ingest(server, plain, ["key PLAIN", "y"])
    files = {}
    for run_id in (BASE, HEAD, SAME, redacted, plain):
        files[run_id] = tmp_path / f"{run_id}.json"
        agentflight.Recording.from_run(server.get(f"/v1/runs/{run_id}").json()).save(files[run_id])
    for a, b in ((BASE, HEAD), (HEAD, BASE), (BASE, SAME), (redacted, plain)):
        for extra in ([], ["--no-payloads"]):
            via_server = run_cli(capsys, "--json", *extra, a, b)
            via_files = run_cli(capsys, "--json", *extra, str(files[a]), str(files[b]))
            via_local = run_cli(capsys, "--json", "--local", *extra, a, b)
            assert via_server[0] == via_files[0] == via_local[0]
            assert json.loads(via_server[1]) == json.loads(via_files[1])
            assert json.loads(via_server[1]) == json.loads(via_local[1])


def test_cli_diff_local_flag_uses_library_limits(
    engine: Engine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with make(engine, max_diff_chars=100) as c:
        ingest(c, BASE, ["x" * 500])
        ingest(c, HEAD, ["y" * 500])
        monkeypatch.setattr(
            cli, "_client", lambda e, k: TestClient(c.app, headers={"Authorization": f"Bearer {k}"})
        )
        code, _, err = run_cli(capsys, "--api-key", TEST_KEY, BASE, HEAD)
        assert code == 2 and "HTTP 413" in err and "--local" in err
        code, out, _ = run_cli(capsys, "--api-key", TEST_KEY, "--local", BASE, HEAD)
        assert code == 1 and "different" in out


def test_cli_diff_reports_unfinished_runs(
    server: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    ingest(server, BASE, ["a"])
    resp = server.post("/v1/spans", json={"spans": spans(HEAD, ["b"], open_run=True)})
    assert resp.status_code == 202
    code, out, _ = run_cli(capsys, BASE, HEAD)
    assert code == 1 and "warning: head run is still running" in out


# --- bundle files (agentflight diff base.afb.jsonl head.afb.jsonl) ---------------------------


def rich_spans(run_id: str, *, city: str, fail: bool) -> list[dict[str, Any]]:
    """A run with a model call (tokens, cost, cache counts), a tool that may fail, and
    non-ASCII text: every stored shape the run totals and payload decoding depend on."""
    A = agentflight.attributes
    root = {
        "trace_id": run_id,
        "span_id": sid(1),
        "name": "run:weather",
        "start_time_ns": 1_000,
        "end_time_ns": 9_000_000,
        "status": "error" if fail else "ok",
        "attributes": {
            A.KIND: A.RUN,
            A.RUN_NAME: "weather",
            A.RUN_METADATA: json.dumps({"c": city}),
        },
    }
    llm = {
        "trace_id": run_id,
        "span_id": sid(2),
        "parent_span_id": sid(1),
        "name": "llm:fake-model-1",
        "start_time_ns": 2_000,
        "end_time_ns": 3_000,
        "status": "ok",
        "attributes": {
            A.KIND: A.LLM,
            A.LLM_MODEL: "fake-model-1",
            A.LLM_MESSAGES: json.dumps([{"role": "user", "content": f"Wetter in {city}? ü"}]),
            A.LLM_RESPONSE: json.dumps(f"CALL get_weather {city}"),
            A.LLM_TOKENS_IN: 7,
            A.LLM_TOKENS_OUT: 4,
            A.LLM_COST_USD: 0.000022,
            A.LLM_CACHE_READ_TOKENS: 3,
        },
    }
    tool = {
        "trace_id": run_id,
        "span_id": sid(3),
        "parent_span_id": sid(1),
        "name": "tool:get_weather",
        "start_time_ns": 4_000,
        "end_time_ns": 5_000,
        "status": "error" if fail else "ok",
        "status_message": "no weather data" if fail else None,
        "attributes": {
            A.KIND: A.TOOL,
            A.TOOL_NAME: "get_weather",
            A.TOOL_ARGS: json.dumps({"city": city}),
            **({A.FAILURE_ID: "lookup"} if fail else {A.TOOL_RESULT: json.dumps("18C")}),
        },
    }
    return [root, llm, tool]


def export_bundle(c: TestClient, path: Path, run_ids: list[str] | None = None) -> Path:
    """Write a bundle the way ``agentflight-server export`` does (the HTTP export streams
    the same bytes); ``run_ids`` None exports every stored run."""
    if run_ids is None:
        resp = c.get("/v1/export")
    else:
        assert len(run_ids) == 1
        resp = c.get(f"/v1/runs/{run_ids[0]}/export")
    assert resp.status_code == 200, resp.text
    path.write_bytes(resp.content)
    return path


def test_cli_diff_bundle_files_match_server_diff(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    base = export_bundle(server, tmp_path / "base.afb.jsonl", [BASE])
    head = export_bundle(server, tmp_path / "head.afb.jsonl", [HEAD])
    same = export_bundle(server, tmp_path / "same.afb.jsonl", [SAME])
    for flags in ([], ["--json"], ["--no-payloads"], ["--json", "--no-payloads"]):
        online = run_cli(capsys, *flags, BASE, HEAD)
        offline = run_cli(capsys, "--endpoint", "http://127.0.0.1:9", *flags, str(base), str(head))
        assert online[0] == offline[0] == 1
        assert online[1] == offline[1] and offline[2] == ""
    code, out, _ = run_cli(capsys, "--endpoint", "http://127.0.0.1:9", str(base), str(same))
    assert code == 0 and out.startswith(f"{BASE} → {SAME}: same")
    assert out == run_cli(capsys, BASE, SAME)[1]


def test_cli_diff_bundle_files_match_server_on_realistic_runs(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    ok_run, failed_run = "3" * 32, "4" * 32
    for run_id, city, fail in ((ok_run, "Delhi", False), (failed_run, "Atlantis", True)):
        resp = server.post("/v1/spans", json={"spans": rich_spans(run_id, city=city, fail=fail)})
        assert resp.status_code == 202, resp.text
    base = export_bundle(server, tmp_path / "ok.afb.jsonl", [ok_run])
    head = export_bundle(server, tmp_path / "failed.afb.jsonl", [failed_run])
    online = run_cli(capsys, "--json", ok_run, failed_run)
    offline = run_cli(capsys, "--json", str(base), str(head))
    assert online[0] == offline[0] == 1
    assert json.loads(online[1]) == json.loads(offline[1])
    # the run document built from the bundle is the one the server returns
    for run_id, path in ((ok_run, base), (failed_run, head)):
        assert bundle_runs.load_run(str(path)) == server.get(f"/v1/runs/{run_id}").json()


def test_cli_diff_bundle_gzip_and_run_against_itself(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    plain = export_bundle(server, tmp_path / "a.afb.jsonl", [BASE])
    gz = tmp_path / "a.afb.jsonl.gz"
    gz.write_bytes(gzip.compress(plain.read_bytes()))
    code, out, _ = run_cli(capsys, str(plain), str(gz))
    assert code == 0 and "same" in out


def test_cli_diff_bundle_with_several_runs(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    both = export_bundle(server, tmp_path / "all.afb.jsonl")  # BASE, HEAD and SAME
    # no way to tell which run is meant: an error that lists them, nothing on stdout
    code, out, err = run_cli(capsys, str(both), str(both))
    assert (code, out) == (2, "")
    assert "holds 3 runs; pick one with PATH#RUN_ID" in err
    assert all(run_id in err for run_id in (BASE, HEAD, SAME))
    # PATH#RUN_ID picks one; the same file serves as both sides
    code, out, _ = run_cli(capsys, f"{both}#{BASE}", f"{both}#{HEAD}")
    assert code == 1 and out == run_cli(capsys, BASE, HEAD)[1]
    assert run_cli(capsys, f"{both}#{BASE}", f"{both}#{SAME}")[0] == 0
    # a run the bundle doesn't hold
    code, out, err = run_cli(capsys, f"{both}#{'9' * 32}", f"{both}#{HEAD}")
    assert (code, out) == (2, "") and f"has no run {'9' * 32}" in err
    # #RUN_ID is for bundles only
    saved = tmp_path / "run.json"
    saved.write_text(json.dumps(server.get(f"/v1/runs/{BASE}").json()))
    code, _, err = run_cli(capsys, f"{saved}#{BASE}", str(both) + f"#{HEAD}")
    assert code == 2 and "picks a run from a bundle" in err


def test_cli_diff_bundle_file_against_stored_run(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    base = export_bundle(server, tmp_path / "base.afb.jsonl", [BASE])
    code, out, _ = run_cli(capsys, "--json", str(base), HEAD)
    assert code == 1
    assert json.loads(out) == json.loads(run_cli(capsys, "--json", BASE, HEAD)[1])
    assert run_cli(capsys, SAME, str(base))[0] == 0


def test_cli_diff_bundle_strict_and_redacted(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    redacted, plain = "1" * 32, "2" * 32
    ingest(server, redacted, [f"key {CANARY}"])
    ingest(server, plain, ["key PLAIN"])
    r = export_bundle(server, tmp_path / "r.afb.jsonl", [redacted])
    p = export_bundle(server, tmp_path / "p.afb.jsonl", [plain])
    code, out, _ = run_cli(capsys, str(r), str(p))
    assert code == 3 and "not comparable" in out and CANARY not in out
    assert run_cli(capsys, "--strict", str(r), str(p))[0] == 1


def test_cli_diff_bad_bundle_files(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    good = export_bundle(server, tmp_path / "good.afb.jsonl", [BASE])
    lines = good.read_text().splitlines(keepends=True)

    def fails(path: Path, message: str) -> None:
        code, out, err = run_cli(capsys, str(path), str(good))
        assert (code, out) == (2, ""), err
        assert message in err and str(path) in err

    fails(tmp_path / "missing.afb.jsonl", "can't read")
    empty = tmp_path / "empty.afb.jsonl"
    empty.write_text("")
    fails(empty, "not a usable bundle")
    junk = tmp_path / "junk.afb.jsonl"
    junk.write_text("hello\n")
    fails(junk, "isn't valid JSON")
    truncated = tmp_path / "truncated.afb.jsonl"
    truncated.write_text("".join(lines[:-1]))  # no end record
    fails(truncated, "no end record")
    edited = tmp_path / "edited.afb.jsonl"
    edited.write_text(good.read_text().replace("query 0", "query 1", 1))
    fails(edited, "corrupt bundle")
    newer = tmp_path / "newer.afb.jsonl"
    newer.write_text(good.read_text().replace('"schema_version":1', '"schema_version":2', 1))
    fails(newer, "schema_version 2 is newer than this AgentFlight reads (1)")
    foreign = tmp_path / "foreign.afb.jsonl"
    foreign.write_text(json.dumps({"type": "header", "format": "something-else"}) + "\n")
    fails(foreign, "not an AgentFlight bundle")
    badgz = tmp_path / "bad.afb.jsonl.gz"
    badgz.write_bytes(b"\x1f\x8b" + b"not gzip")
    fails(badgz, "not a usable bundle")


def test_cli_diff_detects_bundles_by_content(
    server: TestClient, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    three_runs(server)
    export_bundle(server, tmp_path / "x.afb.jsonl", [BASE])
    renamed = tmp_path / "base.jsonl"  # not the usual suffix
    renamed.write_bytes((tmp_path / "x.afb.jsonl").read_bytes())
    assert run_cli(capsys, str(renamed), BASE)[0] == 0
    # a saved run document is still a run document
    saved = tmp_path / "saved.json"
    saved.write_text(json.dumps(server.get(f"/v1/runs/{BASE}").json(), indent=2))
    assert bundle_runs.is_bundle(str(saved)) is False
    assert run_cli(capsys, str(saved), str(renamed))[0] == 0
