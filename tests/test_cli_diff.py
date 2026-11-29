"""The ``agentflight diff`` client command and ``Recording.diff``."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

import agentflight
from agentflight import cli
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
