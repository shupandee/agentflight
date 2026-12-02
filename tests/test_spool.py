"""The bounded on-disk spool: failed exports are kept and retried on the next export."""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import Engine

import agentflight
from agentflight import _spool
from agentflight._spool import SUFFIX, Spool
from agentflight.exporter import AgentFlightExporter, _ExportState, _Outcome, span_to_dict
from agentflight.server import create_app
from agentflight.server.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


class Server:
    """A fake ingest endpoint: answers ``status`` (or 413 above ``max_spans``)."""

    def __init__(self) -> None:
        self.status = 202
        self.max_spans: int | None = None
        self.received: list[list[str]] = []  # span names per accepted request
        self.requests = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        spans = json.loads(request.content)["spans"]
        if self.max_spans is not None and len(spans) > self.max_spans:
            return httpx.Response(413)
        if self.status == 202:
            self.received.append([s["name"] for s in spans])
        return httpx.Response(self.status)

    def exporter(self, spool: Spool | None, **kwargs: Any) -> AgentFlightExporter:
        client = httpx.Client(transport=httpx.MockTransport(self.handler))
        return AgentFlightExporter(client=client, spool=spool, **kwargs)

    @property
    def names(self) -> list[str]:
        return [n for batch in self.received for n in batch]


@pytest.fixture
def server() -> Server:
    return Server()


@pytest.fixture
def spool(tmp_path: Path) -> Spool:
    return Spool(tmp_path / "spool")


@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("AGENTFLIGHT_SPOOL_DIR", raising=False)
    yield
    agentflight.shutdown()


def spans(*names: str) -> list[ReadableSpan]:
    memory = InMemorySpanExporter()
    rec = agentflight.Recorder(memory, batch=False)
    for name in names:
        rec.tracer.start_span(name).end()
    return list(memory.get_finished_spans())


def spool_files(s: Spool) -> list[Path]:
    return sorted(p for p in s.directory.iterdir() if p.name.endswith(SUFFIX))


def test_failed_export_is_spooled_and_sent_on_the_next_export(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool)
    server.status = 503
    assert exporter.export(spans("a", "b")) is SpanExportResult.FAILURE
    assert spool.pending_spans() == 2
    server.status = 202
    assert exporter.export(spans("c")) is SpanExportResult.SUCCESS
    assert server.names == ["a", "b", "c"]  # the spooled batch went first
    assert spool.pending_spans() == 0
    assert spool.dropped == 0


def test_without_a_spool_a_503_batch_is_dropped_and_logged(
    server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    """What the README says: no retry within the export, nothing kept in memory for the
    next one, one warning naming the count; not a queue drop."""
    exporter = server.exporter(None)
    server.status = 503
    with caplog.at_level("WARNING", logger="agentflight.exporter"):
        assert exporter.export(spans("a", "b")) is SpanExportResult.FAILURE
    assert server.requests == 1
    assert [r.name for r in caplog.records] == ["agentflight.exporter"]
    assert "failed to export 2 of 2 spans: HTTP 503 from" in caplog.text
    assert "spooled" not in caplog.text
    server.status = 202
    assert exporter.export(spans("c")) is SpanExportResult.SUCCESS
    assert server.names == ["c"]  # a and b are gone


def test_spooled_batches_are_replayed_oldest_first(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool)
    server.status = 503
    for name in ("first", "second", "third"):
        exporter.export(spans(name))
    assert len(spool_files(spool)) == 3
    server.status = 202
    exporter.export(spans("new"))
    assert server.received == [["first"], ["second"], ["third"], ["new"]]


@pytest.mark.parametrize("status", [500, 502, 503, 408, 429, 401, 403])
def test_failures_that_may_clear_up_are_spooled(server: Server, spool: Spool, status: int) -> None:
    server.status = status
    server.exporter(spool).export(spans("a"))
    assert spool.pending_spans() == 1


def test_transport_errors_and_timeouts_are_spooled(spool: Spool) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    exporter = AgentFlightExporter(
        client=httpx.Client(transport=httpx.MockTransport(handler)), spool=spool
    )
    assert exporter.export(spans("a", "b")) is SpanExportResult.FAILURE
    assert spool.pending_spans() == 2


@pytest.mark.parametrize("status", [400, 404, 422])
def test_permanent_rejections_are_not_spooled(server: Server, spool: Spool, status: int) -> None:
    server.status = status
    server.exporter(spool).export(spans("a"))
    assert spool.pending_spans() == 0


def test_422_is_sent_once_and_dropped_not_retried_or_spooled(
    server: Server, spool: Spool, caplog: pytest.LogCaptureFixture
) -> None:
    exporter = server.exporter(spool)
    server.status = 422
    assert exporter.export(spans("a", "b")) is SpanExportResult.FAILURE
    assert server.requests == 1  # no retry within the export
    assert spool.pending_spans() == 0 and not spool.directory.exists()  # nothing written
    assert "failed to export 2 of 2 spans: HTTP 422" in caplog.text
    assert "spooled" not in caplog.text
    server.status = 202
    exporter.export(spans("c"))
    assert server.requests == 2 and server.names == ["c"]  # "a", "b" are never re-sent


def test_a_spooled_batch_answered_422_on_replay_is_dropped(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool)
    server.status = 503
    exporter.export(spans("old"))
    assert spool.pending_spans() == 1
    server.status = 422  # the replay of "old" is refused for good
    exporter.export([])
    assert spool.pending_spans() == 0 and spool_files(spool) == []
    requests = server.requests
    server.status = 202
    exporter.export([])
    assert server.requests == requests + 1 and server.names == []  # not replayed again


@pytest.mark.parametrize("bad", ["a\ud800b", float("nan"), float("inf")])
def test_a_span_that_cant_be_encoded_is_dropped_alone_not_spooled(
    server: Server, spool: Spool, caplog: pytest.LogCaptureFixture, bad: Any
) -> None:
    """A lone surrogate (not UTF-8) or NaN/Infinity (not JSON) fails while the body is
    encoded, before anything is sent. Only that span is dropped; it used to be spooled
    with the whole batch and fail the same way on every replay."""
    items = [span_to_dict(s) for s in spans("good1", "bad", "good2")]
    items[1]["attributes"]["x"] = bad
    state, out = _ExportState(32), _Outcome()
    server.exporter(spool)._send(items, state, out)
    assert server.names == ["good1", "good2"] and server.requests == 1
    assert (out.retry, out.lost, state.aborted) == ([], 1, None)
    assert out.why is not None and "can't be encoded as JSON" in out.why
    assert "\ud800" not in out.why and "nan" not in out.why  # no values in the reason


def test_a_spooled_span_that_cant_be_encoded_no_longer_blocks_the_spool(
    server: Server, spool: Spool
) -> None:
    """A batch spooled by an older SDK with a lone surrogate in it: on replay the span is
    dropped, the rest is sent, and the file is gone."""
    items = [span_to_dict(s) for s in spans("old1", "bad", "old2")]
    items[1]["status_message"] = "ValueError: \ud800"
    assert spool.put(items)
    assert server.exporter(spool).export(spans("new")) is SpanExportResult.SUCCESS
    assert server.names == ["old1", "old2", "new"]
    assert spool.pending_spans() == 0 and spool_files(spool) == []


def test_unstorable_spans_in_a_real_batch_are_rejected_alone(
    engine: Engine, spool: Spool, caplog: pytest.LogCaptureFixture
) -> None:
    """Against the real server, a span with a value nested past the limit is rejected on
    its own (202, ``rejected: 1``); the SDK logs it and neither retries nor spools it."""
    from agentflight import jsonsafe

    deep: Any = "leaf"
    for _ in range(jsonsafe.MAX_DEPTH + 1):
        deep = [deep]
    with TestClient(create_app(engine, Settings(auth_disabled=True))) as api:
        exporter = AgentFlightExporter(client=api, spool=spool)
        good = spans("good1", "good2")
        bad = span_to_dict(spans("bad")[0])
        bad["attributes"]["x"] = deep
        items = [span_to_dict(good[0]), bad, span_to_dict(good[1])]
        state, out = _ExportState(32), _Outcome()
        exporter._send(items, state, out)
        assert (out.retry, out.lost, state.rejected) == ([], 0, 1)
        assert "nested more than" in state.rejected_why
        names = {
            e["name"]
            for r in api.get("/v1/runs").json()["runs"]
            for e in api.get(f"/v1/runs/{r['id']}").json()["events"]
        }
        assert names == {"good1", "good2"}
    assert spool.pending_spans() == 0


def test_a_single_span_over_the_body_cap_is_not_spooled(server: Server, spool: Spool) -> None:
    server.max_spans = 0  # every request is "too large"
    server.exporter(spool).export(spans("huge"))
    assert spool.pending_spans() == 0


def test_replay_respects_the_attempt_cap(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool, max_attempts=2)
    server.status = 503
    for name in ("s1", "s2", "s3"):
        exporter.export(spans(name))
    server.status = 202
    exporter.export(spans("new1"))  # 2 requests: s1, s2; then the cap is reached
    assert server.received == [["s1"], ["s2"]]
    assert server.requests == 3 + 2
    assert spool.pending_spans() == 2  # s3 and new1 wait on disk, nothing is lost
    exporter.export(spans("new2"))
    exporter.export(spans("new3"))
    assert server.names == ["s1", "s2", "s3", "new1", "new2", "new3"]
    assert spool.pending_spans() == 0
    assert spool.dropped == 0


def test_replayed_batches_are_split_on_413(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool)
    server.status = 503
    exporter.export(spans("a", "b", "c", "d"))
    server.status = 202
    server.max_spans = 2
    assert exporter.export([]) is SpanExportResult.SUCCESS
    assert server.received == [["a", "b"], ["c", "d"], []]
    assert spool.pending_spans() == 0


def test_a_partly_sent_file_keeps_only_the_unsent_spans(server: Server, spool: Spool) -> None:
    exporter = server.exporter(spool)
    server.status = 503
    exporter.export(spans("a", "b", "c", "d"))
    (before,) = spool_files(spool)
    born = before.name.split("-")[0]

    calls = 0
    original = server.handler

    def first_half_only(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(413)  # split ...
        if calls == 2:
            server.status = 202
            return original(request)  # ... first half stored ...
        server.status = 503
        return original(request)  # ... then the server goes down again

    exporter._client = httpx.Client(transport=httpx.MockTransport(first_half_only))
    exporter.export([])
    assert server.names == ["a", "b"]
    (after,) = spool_files(spool)
    assert after.name.split("-")[0] == born  # still first in line
    assert [s["name"] for s in json.loads(after.read_bytes())["spans"]] == ["c", "d"]
    assert spool.dropped == 0


def test_directory_and_files_are_private(tmp_path: Path, server: Server) -> None:
    old = os.umask(0)
    try:
        s = Spool(tmp_path / "a" / "spool")
        server.status = 503
        server.exporter(s).export(spans("a"))
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(s.directory).st_mode) == 0o700
    (f,) = spool_files(s)
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_an_existing_open_directory_is_tightened(tmp_path: Path) -> None:
    d = tmp_path / "spool"
    d.mkdir()
    d.chmod(0o755)
    assert Spool(d).put([{"name": "a"}])
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o700


def test_a_symlinked_directory_is_refused(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    s = Spool(tmp_path / "link")
    with caplog.at_level("WARNING"):
        assert not s.put([{"name": "a"}])
    assert "not a directory" in caplog.text
    assert list(real.iterdir()) == []
    assert s.dropped == 1


def test_size_cap_deletes_the_oldest_files(tmp_path: Path, server: Server) -> None:
    one = len(json.dumps({"v": 1, "spans": [span_to_dict(spans("x")[0])]}, separators=(",", ":")))
    s = Spool(tmp_path / "spool", max_bytes=int(one * 3.5))
    exporter = server.exporter(s)
    server.status = 503
    for i in range(6):
        exporter.export(spans(f"s{i}"))
    files = spool_files(s)
    assert sum(f.stat().st_size for f in files) <= s.max_bytes
    assert len(files) == 3
    assert s.dropped == 3
    server.status = 202
    exporter.export([])
    assert server.names == ["s3", "s4", "s5"]  # the newest were kept


def test_a_batch_bigger_than_the_whole_spool_is_lost(tmp_path: Path, server: Server) -> None:
    s = Spool(tmp_path / "spool", max_bytes=100)
    server.status = 503
    assert server.exporter(s).export(spans("a", "b")) is SpanExportResult.FAILURE
    assert spool_files(s) == []
    assert s.dropped == 2


def test_age_cap_deletes_expired_files(tmp_path: Path, server: Server) -> None:
    s = Spool(tmp_path / "spool", max_age_s=60)
    assert s.put([{"name": "fresh"}])
    old_ns = 1_000_000_000_000_000_000
    (s.directory / f"{old_ns:020d}-1-000000-2{SUFFIX}").write_text(
        json.dumps({"v": 1, "spans": [{"name": "old1"}, {"name": "old2"}]})
    )
    server.exporter(s).export([])
    assert server.names == ["fresh"]
    assert s.dropped == 2
    assert spool_files(s) == []


def test_stale_temporary_files_are_cleaned_up(spool: Spool) -> None:
    assert spool.put([{"name": "a"}])
    stale = spool.directory / ".tmp-crashed-mid-write"
    stale.write_text("{")
    os.utime(stale, (1, 1))
    assert spool.put([{"name": "b"}])
    assert not stale.exists()


def test_disk_full_is_fail_open(
    spool: Spool, server: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def full(fd: int, data: Any) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(_spool.os, "write", full)
    exporter = server.exporter(spool)
    server.status = 503
    with caplog.at_level("WARNING"):
        assert exporter.export(spans("a")) is SpanExportResult.FAILURE
        assert exporter.export(spans("b")) is SpanExportResult.FAILURE
    assert list(spool.directory.iterdir()) == []  # no half-written file left behind
    assert spool.dropped == 2
    assert caplog.text.count("No space left") == 1  # warned once


def test_unwritable_directory_is_fail_open(tmp_path: Path, server: Server) -> None:
    d = tmp_path / "ro"
    d.mkdir(mode=0o700)
    d.chmod(0o500)
    try:
        s = Spool(d)
        server.status = 503
        assert server.exporter(s).export(spans("a")) is SpanExportResult.FAILURE
        assert s.dropped == 1
    finally:
        d.chmod(0o700)
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    s = Spool(blocked / "spool")
    assert not s.put([{"name": "a"}])
    assert s.dropped == 1


def test_corrupt_files_are_skipped_and_deleted(
    spool: Spool, server: Server, caplog: pytest.LogCaptureFixture
) -> None:
    assert spool.put([{"name": "good"}])
    d = spool.directory
    born = 2_000_000_000_000_000_000
    for i, content in enumerate(
        [b"{not json", b'{"v": 1, "spans": [1, 2]}', b'{"v": 99}', b"\xff"]
    ):
        (d / f"{born + i:020d}-1-000000-1{SUFFIX}").write_bytes(content)
    (d / "notes.txt").write_text("not ours")  # unrelated files are left alone
    with caplog.at_level("WARNING"):
        assert server.exporter(spool).export([]) is SpanExportResult.SUCCESS
    assert server.names == ["good"]
    assert spool_files(spool) == []
    assert (d / "notes.txt").exists()
    assert spool.dropped == 4
    assert caplog.text.count("skipping a corrupt") == 1


@pytest.fixture
def c(engine: Engine) -> TestClient:
    return TestClient(create_app(engine, Settings(auth_disabled=True)), follow_redirects=False)


@pytest.mark.filterwarnings("ignore:You should not use the 'timeout' argument")
def test_crash_restart_replays_spooled_spans(tmp_path: Path, c: TestClient) -> None:
    spool_dir = tmp_path / "spool"
    child = textwrap.dedent(
        f"""
        import os, sys
        import agentflight
        agentflight.configure("http://127.0.0.1:9", spool_dir={str(spool_dir)!r}, timeout=0.5)
        with agentflight.run("before-crash") as r:
            agentflight.decision("step", 1)
        assert agentflight.flush(timeout_millis=10_000)
        print(r.run_id)
        sys.stdout.flush()
        os._exit(1)  # crash: no shutdown, no atexit
        """
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    out = subprocess.run(
        [sys.executable, "-c", child], env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 1, out.stderr
    crashed_run = out.stdout.strip()
    assert Spool(spool_dir).pending_spans() == 2  # the decision and the run span

    # A new process starts with the server back up: its first export sends the spool.
    exporter = AgentFlightExporter("http://testserver", client=c, spool=Spool(spool_dir))
    agentflight.configure(exporter=exporter, batch=True)
    with agentflight.run("after-restart"):
        pass
    assert agentflight.flush(timeout_millis=10_000)
    run = c.get(f"/v1/runs/{crashed_run}").json()
    assert run["status"] == "ok"
    assert run["event_count"] == 2
    assert Spool(spool_dir).pending_spans() == 0


def test_spool_never_runs_on_the_agent_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: set[str] = set()
    put, replay = Spool.put, Spool.replay

    def spy_put(self: Spool, items: list[dict[str, Any]]) -> bool:
        threads.add(threading.current_thread().name)
        return put(self, items)

    def spy_replay(self: Spool) -> Any:
        threads.add(threading.current_thread().name)
        return replay(self)

    monkeypatch.setattr(Spool, "put", spy_put)
    monkeypatch.setattr(Spool, "replay", spy_replay)
    rec = agentflight.configure("http://127.0.0.1:9", spool_dir=tmp_path / "s", timeout=0.5)
    assert rec.spool is not None
    for n in range(3):
        with agentflight.run(f"r{n}"):
            agentflight.decision("d", n)
    assert agentflight.flush(timeout_millis=10_000)
    assert threads
    assert threading.current_thread().name not in threads
    assert rec.spool.pending_spans() == 6


def test_spool_is_off_by_default_and_needs_batch_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    assert agentflight.configure("http://127.0.0.1:9").spool is None
    with caplog.at_level("WARNING"):
        rec = agentflight.configure("http://127.0.0.1:9", batch=False, spool_dir=tmp_path)
    assert rec.spool is None
    assert "spool needs batch=True" in caplog.text
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_DIR", str(tmp_path / "env"))
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_MAX_BYTES", "4096")
    rec = agentflight.configure("http://127.0.0.1:9")
    assert rec.spool is not None
    assert rec.spool.directory == tmp_path / "env"
    assert rec.spool.max_bytes == 4096


def test_failed_run_span_is_spooled_and_closes_the_run_later(tmp_path: Path, c: TestClient) -> None:
    spool_dir = tmp_path / "spool"
    agentflight.configure("http://127.0.0.1:9", spool_dir=spool_dir, timeout=0.5)
    with agentflight.run("offline") as r:
        pass
    assert agentflight.flush(timeout_millis=10_000)
    agentflight.shutdown()
    assert Spool(spool_dir).pending_spans() == 1  # the run span, from the run lane

    exporter = AgentFlightExporter("http://testserver", client=c, spool=Spool(spool_dir))
    assert exporter.export([]) is SpanExportResult.SUCCESS
    assert c.get(f"/v1/runs/{r.run_id}").json()["status"] == "ok"


# Settings


def test_kill_switch_turns_the_spool_off_even_with_a_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert agentflight.configure("http://127.0.0.1:9", spool_dir=tmp_path).spool is not None
    assert (
        agentflight.configure("http://127.0.0.1:9", spool_dir=tmp_path, spool_enabled=False).spool
        is None
    )
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_DIR", str(tmp_path / "env"))
    for off in ("false", "0", "no", "OFF"):
        monkeypatch.setenv("AGENTFLIGHT_SPOOL_ENABLED", off)
        assert agentflight.configure("http://127.0.0.1:9").spool is None, off
        assert agentflight.configure("http://127.0.0.1:9", spool_dir=tmp_path).spool is None, off
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_ENABLED", "true")
    assert agentflight.configure("http://127.0.0.1:9").spool is not None
    # An explicit argument wins over the environment.
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_ENABLED", "false")
    rec = agentflight.configure("http://127.0.0.1:9", spool_enabled=True)
    assert rec.spool is not None and rec.spool.directory == tmp_path / "env"


def test_disabled_spool_drops_failed_batches_and_writes_nothing(
    tmp_path: Path, server: Server
) -> None:
    server.status = 503
    directory = tmp_path / "spool"
    agentflight.configure(
        "http://127.0.0.1:9", spool_dir=directory, spool_enabled=False, timeout=0.2
    )
    with agentflight.run("offline"):
        pass
    assert agentflight.flush(timeout_millis=10_000)
    assert not directory.exists()


@pytest.mark.parametrize("bad", ["abc", "1.5", ""])
def test_a_non_numeric_size_or_age_in_the_environment_is_ignored(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad: str,
) -> None:
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_MAX_BYTES", bad)
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_MAX_AGE_SECONDS", bad)
    with caplog.at_level("WARNING"):
        rec = agentflight.configure("http://127.0.0.1:9")
    assert rec.spool is not None
    assert rec.spool.max_bytes == _spool.DEFAULT_SPOOL_MAX_BYTES
    assert rec.spool.max_age_s == _spool.DEFAULT_SPOOL_MAX_AGE_SECONDS
    if bad:
        assert "ignoring AGENTFLIGHT_SPOOL_MAX_BYTES" in caplog.text


def _spool_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "spool" in r.getMessage()]


@pytest.mark.parametrize(
    ("kwargs", "env", "needle"),
    [
        ({"spool_max_bytes": 0}, {}, "spool_max_bytes=0"),
        ({"spool_max_bytes": -1}, {}, "spool_max_bytes=-1"),
        ({"spool_max_age_s": 0}, {}, "spool_max_age_s=0"),
        ({"spool_max_age_s": -60}, {}, "spool_max_age_s=-60"),
        ({}, {"AGENTFLIGHT_SPOOL_MAX_BYTES": "0"}, "AGENTFLIGHT_SPOOL_MAX_BYTES='0'"),
        ({}, {"AGENTFLIGHT_SPOOL_MAX_BYTES": "-5"}, "AGENTFLIGHT_SPOOL_MAX_BYTES='-5'"),
        ({}, {"AGENTFLIGHT_SPOOL_MAX_AGE_SECONDS": "0"}, "AGENTFLIGHT_SPOOL_MAX_AGE_SECONDS='0'"),
    ],
)
def test_a_cap_of_zero_or_less_disables_the_spool_with_one_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    kwargs: dict[str, Any],
    env: dict[str, str],
    needle: str,
) -> None:
    """In code or in the environment, 0 means "nothing on disk", never the 64 MiB default."""
    directory = tmp_path / "spool"
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with caplog.at_level("WARNING"):
        rec = agentflight.configure(
            "http://127.0.0.1:9", spool_dir=directory, timeout=0.2, **kwargs
        )
    warnings = _spool_warnings(caplog)
    assert len(warnings) == 1 and needle in warnings[0] and "disabled" in warnings[0]
    assert rec.spool is None
    # Recording carries on: a run is recorded and exported (here the server is down), the
    # agent isn't disturbed, and nothing is written to disk.
    with agentflight.run("still-recording") as r:
        agentflight.decision("step", 1)
    assert r.run_id
    assert agentflight.flush(timeout_millis=10_000)
    assert not directory.exists()


def test_the_kill_switch_overriding_a_directory_logs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("WARNING"):
        agentflight.configure(
            "http://127.0.0.1:9", spool_dir=tmp_path / "code", spool_enabled=False
        )
    (message,) = _spool_warnings(caplog)
    assert str(tmp_path / "code") in message and "turned off" in message
    caplog.clear()
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_DIR", str(tmp_path / "env"))
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_ENABLED", "false")
    with caplog.at_level("WARNING"):
        agentflight.configure("http://127.0.0.1:9")
    (message,) = _spool_warnings(caplog)
    assert str(tmp_path / "env") in message
    caplog.clear()
    monkeypatch.delenv("AGENTFLIGHT_SPOOL_DIR")
    with caplog.at_level("WARNING"):  # nothing to override: nothing to say
        agentflight.configure("http://127.0.0.1:9")
    assert _spool_warnings(caplog) == []


def test_arguments_override_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_DIR", str(tmp_path / "env"))
    monkeypatch.setenv("AGENTFLIGHT_SPOOL_MAX_BYTES", "4096")
    rec = agentflight.configure(
        "http://127.0.0.1:9",
        spool_dir=tmp_path / "arg",
        spool_max_bytes=8192,
        spool_max_age_s=60,
    )
    assert rec.spool is not None
    assert (rec.spool.directory, rec.spool.max_bytes, rec.spool.max_age_s) == (
        tmp_path / "arg",
        8192,
        60,
    )


# Several processes (or threads) on one directory


def test_processes_writing_to_one_spool_never_collide_or_corrupt(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    writers, batches, per_batch = 4, 25, 3
    child = textwrap.dedent(
        f"""
        import sys
        from agentflight._spool import Spool
        spool = Spool({str(directory)!r})
        who = sys.argv[1]
        for i in range({batches}):
            spans = [{{"name": f"{{who}}-{{i}}-{{j}}"}} for j in range({per_batch})]
            assert spool.put(spans)
        assert spool.dropped == 0
        """
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", child, f"p{n}"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for n in range(writers)
    ]
    for proc in procs:
        _, err = proc.communicate(timeout=120)
        assert proc.returncode == 0, err

    spool = Spool(directory)
    files = spool.files()
    assert len(files) == writers * batches
    assert len({f.path.name for f in files}) == len(files)  # pid in the name: no overwrites
    assert not [p for p in directory.iterdir() if p.name.startswith(".tmp-")]
    seen = [s["name"] for _, batch in spool.replay() for s in batch]
    assert len(seen) == writers * batches * per_batch == len(set(seen))
    assert spool.dropped == 0


def test_two_replayers_and_a_writer_on_one_directory_lose_nothing(
    tmp_path: Path, server: Server
) -> None:
    """Separate Spool objects share no locks, like separate processes would not."""
    directory = tmp_path / "shared"
    total = 60
    delivered: list[str] = []
    lock = threading.Lock()
    errors: list[BaseException] = []

    def make() -> AgentFlightExporter:
        def handler(request: httpx.Request) -> httpx.Response:
            names = [s["name"] for s in json.loads(request.content)["spans"]]
            with lock:
                delivered.extend(names)
            return httpx.Response(202)

        client = httpx.Client(transport=httpx.MockTransport(handler))
        return AgentFlightExporter(client=client, spool=Spool(directory))

    writer = Spool(directory)
    stop = threading.Event()

    def write() -> None:
        try:
            for i in range(total):
                assert writer.put([{"name": f"s{i}"}])
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def replay(exporter: AgentFlightExporter) -> None:
        try:
            while not stop.is_set():
                assert exporter.export([]) is SpanExportResult.SUCCESS
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    a, b = make(), make()
    threads = [threading.Thread(target=replay, args=(x,)) for x in (a, b)]
    threads.append(threading.Thread(target=write))
    for t in threads:
        t.start()
    threads[-1].join(timeout=60)
    stop.set()
    for t in threads[:-1]:
        t.join(timeout=60)
    assert not errors
    assert a.export([]) is SpanExportResult.SUCCESS  # whatever the others left behind
    # At-least-once: a file read by both replayers may be sent twice (ingest is idempotent).
    assert {f"s{i}" for i in range(total)} <= set(delivered)
    assert Spool(directory).pending_spans() == 0
    assert writer.dropped == 0


# Sharing one directory is safe (no locking): in-flight files are protected from eviction


def _size(spans_: list[dict[str, Any]]) -> int:
    return len(json.dumps({"v": 1, "spans": spans_}, separators=(",", ":")))


def test_cap_eviction_never_removes_a_file_another_spool_is_sending(tmp_path: Path) -> None:
    batch = [{"name": "x" * 50}]
    directory = tmp_path / "shared"
    cap = int(_size(batch) * 3.5)
    sender, writer = Spool(directory, max_bytes=cap), Spool(directory, max_bytes=cap)
    for _ in range(3):
        assert sender.put(batch)
    oldest = spool_files(sender)[0]
    replay = sender.replay()
    f, items = next(replay)  # `sender` is now sending the oldest file
    assert f.path == oldest

    # `writer` (think: another process) needs room; the oldest file is the eviction victim.
    assert writer.put(batch)
    assert oldest.exists()
    assert len(spool_files(writer)) == 3  # it evicted the next oldest instead
    assert sum(p.stat().st_size for p in spool_files(writer)) <= cap

    # The send fails entirely: the file is still there to retry.
    sender.settle(f, len(items), items)
    replay.close()
    assert oldest.exists()
    assert not [p for p in directory.iterdir() if ".sending" in p.name]


def test_eviction_skips_in_flight_files_but_the_cap_still_holds(tmp_path: Path) -> None:
    batch = [{"name": "x" * 50}]
    cap = int(_size(batch) * 2.5)
    a, b = Spool(tmp_path / "s", max_bytes=cap), Spool(tmp_path / "s", max_bytes=cap)
    assert a.put(batch) and a.put(batch)
    replay = a.replay()
    held = [next(replay)]  # file 1 in flight; file 2 is next in line
    # Everything evictable goes, but never the in-flight file, and never past the cap.
    for _ in range(4):
        b.put(batch)
    assert held[0][0].path.exists()
    assert sum(p.stat().st_size for p in spool_files(b)) <= cap
    replay.close()
    assert b.put(batch)  # once the send is over, its file can be evicted again
    assert sum(p.stat().st_size for p in spool_files(b)) <= cap


def test_a_crashed_senders_marker_protects_nothing_for_ever(tmp_path: Path) -> None:
    batch = [{"name": "x" * 50}]
    cap = int(_size(batch) * 1.5)
    a, b = Spool(tmp_path / "s", max_bytes=cap), Spool(tmp_path / "s", max_bytes=cap)
    assert a.put(batch)
    replay = a.replay()
    f, _ = next(replay)
    (marker,) = [p for p in (tmp_path / "s").iterdir() if ".sending-" in p.name]
    assert b.put(batch) is False  # protected while the marker is fresh: no room, so lost
    assert b.dropped == 1
    assert f.path.exists()
    old = time.time() - _spool.IN_FLIGHT_STALE_SECONDS - 5
    os.utime(marker, (old, old))  # the sender crashed long ago
    assert b.put(batch)
    assert not f.path.exists()  # evicted for the newer batch
    assert not marker.exists()  # and the stale marker was cleaned up
    replay.close()


def test_evict_puts_back_a_file_whose_sender_marked_it_meanwhile(tmp_path: Path) -> None:
    a, b = Spool(tmp_path / "s"), Spool(tmp_path / "s")
    assert a.put([{"name": "a"}])
    (f,) = a.files()
    a._mark(f)
    assert b._evict(f) is False
    assert f.path.exists()
    assert not [p for p in (tmp_path / "s").iterdir() if p.name.startswith(".tmp-")]
    a._unmark(f)
    assert b._evict(f) is True
    assert not f.path.exists() and b.dropped == 1


def test_a_file_sent_and_deleted_by_another_process_is_skipped_silently(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    directory = tmp_path / "shared"
    mine, other = Spool(directory), Spool(directory)
    for name in ("a", "b", "c"):
        assert mine.put([{"name": name}])
    replay = mine.replay()  # lists all three files
    first, _ = next(replay)
    first_path, second, third = [f.path for f in other.files()]
    # Meanwhile another process sends and deletes the second file, and evicts the third.
    second.unlink()
    assert other._evict(other.files()[-1]) is True
    assert not third.exists()
    mine.settle(first, 1, [])
    with caplog.at_level("DEBUG", logger="agentflight"):
        rest = list(replay)  # the two missing files are skipped without a word
    assert rest == []
    assert caplog.text == ""
    assert not first_path.exists()
    assert mine.dropped == 0  # nothing of ours was lost or corrupt
    assert not [p for p in directory.iterdir() if ".sending-" in p.name]


def test_a_sender_that_loses_the_race_to_an_evictor_skips_the_file(tmp_path: Path) -> None:
    s = Spool(tmp_path / "s")
    assert s.put([{"name": "a"}])
    (f,) = s.files()
    aside = f.path.with_name(".tmp-evict-1-1-" + f.path.name)
    os.rename(f.path, aside)  # an evictor holds it aside, deciding
    assert list(s.replay()) == []
    assert not [p for p in (tmp_path / "s").iterdir() if ".sending-" in p.name]


def test_eviction_in_another_process_never_removes_the_file_being_sent(tmp_path: Path) -> None:
    directory = tmp_path / "shared"
    batch = [{"name": "x" * 50}]
    cap = int(_size(batch) * 2.5)
    seed = Spool(directory, max_bytes=cap)
    assert seed.put(batch) and seed.put(batch)
    oldest = spool_files(seed)[0]
    sender = textwrap.dedent(
        f"""
        import sys
        from agentflight._spool import Spool
        spool = Spool({str(directory)!r}, max_bytes={cap})
        replay = spool.replay()
        f, items = next(replay)          # sending the oldest file
        print("sending", f.path.name, flush=True)
        sys.stdin.readline()             # hold it until the parent has tried to evict it
        spool.settle(f, len(items), items)  # the send failed: it stays for later
        replay.close()
        """
    )
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    proc = subprocess.Popen(
        [sys.executable, "-c", sender],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().split()[1] == oldest.name
        writer = Spool(directory, max_bytes=cap)
        for _ in range(5):  # enough pressure to evict every other file
            writer.put(batch)
        assert oldest.exists()
        assert sum(p.stat().st_size for p in spool_files(writer)) <= cap
    finally:
        proc.stdin.write("\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        _, err = proc.communicate(timeout=60)
    assert proc.returncode == 0, err
    assert oldest.exists()  # still there after the failed send


def test_every_file_the_spool_creates_is_owner_only_whatever_the_umask(tmp_path: Path) -> None:
    """Spooled batches, rewritten partial files and sending markers: 0600; directory: 0700."""
    old = os.umask(0)
    try:
        s = Spool(tmp_path / "spool")
        assert s.put([{"name": "a"}, {"name": "b"}])
        replay = s.replay()
        f, items = next(replay)
        markers = [p for p in s.directory.iterdir() if ".sending-" in p.name]
        marker_mode = stat.S_IMODE(os.stat(markers[0]).st_mode)
        s.settle(f, len(items), items[1:])  # sent one, one left: the file is rewritten
        replay.close()
    finally:
        os.umask(old)
    assert len(markers) == 1
    assert marker_mode == 0o600
    assert stat.S_IMODE(os.stat(s.directory).st_mode) == 0o700
    (rewritten,) = spool_files(s)
    assert stat.S_IMODE(os.stat(rewritten).st_mode) == 0o600
    assert json.loads(rewritten.read_text())["spans"] == [{"name": "b"}]
