"""Concurrent batches for the same new run (or the same spans) are all stored: no 5xx,
no lost spans, and totals recomputed over every stored event.

SQLite runs on a database file (the in-memory database shares one connection); CI also
runs these against Postgres (AGENTFLIGHT_TEST_DATABASE_URL).
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import IntegrityError, OperationalError

from agentflight.server import create_app, service
from agentflight.server.db import make_engine, session_factory
from agentflight.server.models import Base, Event, Run
from agentflight.server.schemas import SpanIn
from agentflight.server.settings import Settings

KEY = "race-key-0123456789abcdef0123456789"
THREADS = 8
ROUNDS = 5


@pytest.fixture
def shared_engine(tmp_path: Path) -> Iterator[Engine]:
    url = os.environ.get("AGENTFLIGHT_TEST_DATABASE_URL") or f"sqlite:///{tmp_path}/race.db"
    engine = make_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    Base.metadata.drop_all(engine)
    engine.dispose()


def _run_span(trace: str, root: str, start: int) -> dict[str, Any]:
    return {
        "trace_id": trace,
        "span_id": root,
        "name": "race",
        "start_time_ns": start,
        "end_time_ns": start + 1_000,
        "status": "ok",
        "attributes": {"agentflight.kind": "run", "agentflight.run.name": "race"},
    }


def _llm_span(trace: str, root: str, start: int, i: int) -> dict[str, Any]:
    return {
        "trace_id": trace,
        "span_id": secrets.token_hex(8),
        "parent_span_id": root,
        "name": f"llm-{i}",
        "start_time_ns": start + 10 + i,
        "end_time_ns": start + 20 + i,
        "status": "ok",
        "attributes": {
            "agentflight.kind": "llm",
            "agentflight.llm.tokens_in": 100,
            "agentflight.llm.tokens_out": 10,
            "agentflight.llm.cache_read_tokens": 40,
            "agentflight.llm.cache_write_tokens": 5,
        },
    }


def _batches(trace: str) -> list[list[dict[str, Any]]]:
    """One batch per thread: the same run span, plus a span of its own."""
    root, start = secrets.token_hex(8), 1_000_000
    run = _run_span(trace, root, start)
    return [[run, _llm_span(trace, root, start, i)] for i in range(THREADS)]


def _all_at_once(work: Callable[[int], Any]) -> list[Any]:
    barrier = threading.Barrier(THREADS)
    results: list[Any] = [None] * THREADS

    def go(i: int) -> None:
        barrier.wait()
        try:
            results[i] = work(i)
        except BaseException as exc:  # reported by the asserting thread
            results[i] = exc

    threads = [threading.Thread(target=go, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


def _assert_stored(engine: Engine, trace: str) -> None:
    with session_factory(engine)() as session:
        run = session.get(Run, trace)
        assert run is not None
        count = session.scalar(select(func.count()).where(Event.run_id == trace))
        assert count == THREADS + 1  # the shared run span once, every thread's own span
        assert run.status == "ok" and run.name == "race"
        assert (run.event_count, run.llm_calls) == (THREADS + 1, THREADS)
        assert (run.tokens_in, run.tokens_out) == (100 * THREADS, 10 * THREADS)
        assert (run.tokens_cache_read, run.tokens_cache_write) == (40 * THREADS, 5 * THREADS)


def test_concurrent_ingest_of_one_new_run(shared_engine: Engine) -> None:
    sessions = session_factory(shared_engine)
    for _ in range(ROUNDS):
        trace = secrets.token_hex(16)
        batches = [[SpanIn(**s) for s in b] for b in _batches(trace)]

        def ingest(i: int, batches: list[list[SpanIn]] = batches) -> list[str]:
            with sessions() as session:
                return service.ingest_spans(session, batches[i])

        results = _all_at_once(ingest)
        assert results == [[trace]] * THREADS, results
        _assert_stored(shared_engine, trace)


def test_concurrent_resends_of_the_same_spans_of_a_stored_run(shared_engine: Engine) -> None:
    """The run row exists; every batch re-sends the same run span and the same tool span
    (the event read-then-insert race), plus a span of its own."""
    sessions = session_factory(shared_engine)
    for _ in range(ROUNDS):
        trace = secrets.token_hex(16)
        raw = _batches(trace)
        with sessions() as session:
            service.ingest_spans(session, [SpanIn(**raw[0][0])])  # the run span, alone
        tool = {**raw[0][1], "span_id": secrets.token_hex(8), "name": "shared-tool"}
        tool["attributes"] = {"agentflight.kind": "tool", "agentflight.tool.name": "t"}
        batches = [[SpanIn(**s) for s in [*b, tool]] for b in raw]

        def ingest(i: int, batches: list[list[SpanIn]] = batches) -> list[str]:
            with sessions() as session:
                return service.ingest_spans(session, batches[i])

        assert _all_at_once(ingest) == [[trace]] * THREADS
        with sessions() as session:
            run = session.get(Run, trace)
            assert run is not None
            assert (run.event_count, run.tool_calls, run.llm_calls) == (
                THREADS + 2,
                1,
                THREADS,
            )
            assert (run.tokens_in, run.tokens_cache_read) == (100 * THREADS, 40 * THREADS)


def _span(trace: str, span_id: str, kind: str, start: int, root: str) -> SpanIn:
    attrs: dict[str, Any] = {"agentflight.kind": kind}
    if kind == "llm":
        attrs.update(_llm_span(trace, root, 0, 0)["attributes"])
    return SpanIn(
        trace_id=trace,
        span_id=span_id,
        parent_span_id=None if kind == "run" else root,
        name=kind,
        start_time_ns=start,
        end_time_ns=start + 5,
        status="ok",
        attributes=attrs,
    )


def _b_reads_then_a_commits(
    engine: Engine, a: list[SpanIn], b: list[SpanIn], monkeypatch: pytest.MonkeyPatch
) -> dict[str, int]:
    """Batch B reads, then waits (at the clock read that follows the reads) while batch A is
    ingested and committed; then B writes. Returns how many times each batch ran."""
    sessions = session_factory(engine)
    b_read, a_done = threading.Event(), threading.Event()
    runs = {"A": 0, "B": 0}
    real = time.time_ns

    class Clock:
        @staticmethod
        def time_ns() -> int:
            name = threading.current_thread().name
            runs[name] += 1
            if name == "B" and runs["B"] == 1:
                b_read.set()
                assert a_done.wait(10)
            return real()

    monkeypatch.setattr(service, "time", Clock())
    results: dict[str, Any] = {}

    def ingest(name: str, batch: list[SpanIn]) -> None:
        try:
            with sessions() as session:
                results[name] = service.ingest_spans(session, batch)
        except BaseException as exc:
            results[name] = exc
        finally:
            if name == "A":
                a_done.set()

    tb = threading.Thread(target=ingest, args=("B", b), name="B")
    tb.start()
    assert b_read.wait(10)
    ta = threading.Thread(target=ingest, args=("A", a), name="A")
    ta.start()
    ta.join(20)
    tb.join(20)
    trace = b[0].trace_id
    assert results == {"A": [trace], "B": [trace]}, results
    return runs


sqlite_only = pytest.mark.skipif(
    bool(os.environ.get("AGENTFLIGHT_TEST_DATABASE_URL", "").startswith("postgresql")),
    reason="Postgres locks the batch's runs before reading, so B can't read stale rows",
)


@sqlite_only
def test_a_batch_that_read_stale_rows_keeps_the_other_batchs_spans_and_start(
    shared_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite reads without the write lock: B reads the run, A stores the run span (start
    100) and a span, then B stores a different span. Totals are recomputed in SQL inside
    B's write transaction, so they count A's spans; the run's start is A's run span's,
    not the start B read."""
    trace, root = secrets.token_hex(16), secrets.token_hex(8)
    with session_factory(shared_engine)() as session:
        service.ingest_spans(session, [_span(trace, secrets.token_hex(8), "llm", 200, root)])
    a = [_span(trace, root, "run", 100, root), _span(trace, secrets.token_hex(8), "llm", 300, root)]
    b = [_span(trace, secrets.token_hex(8), "llm", 150, root)]
    assert _b_reads_then_a_commits(shared_engine, a, b, monkeypatch) == {"A": 1, "B": 1}
    with session_factory(shared_engine)() as session:
        run = session.get(Run, trace)
        assert run is not None
        assert (run.event_count, run.llm_calls) == (4, 3)
        assert (run.tokens_in, run.tokens_out) == (300, 30)
        assert (run.tokens_cache_read, run.tokens_cache_write) == (120, 15)
        assert (run.root_span_id, run.status, run.start_time_ns) == (root, "ok", 100)


@sqlite_only
def test_a_batch_that_lost_the_insert_of_a_span_is_redone(
    shared_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, root = secrets.token_hex(16), secrets.token_hex(8)
    with session_factory(shared_engine)() as session:
        service.ingest_spans(session, [_span(trace, root, "run", 100, root)])
    shared = secrets.token_hex(8)
    a = [
        _span(trace, shared, "llm", 110, root),
        _span(trace, secrets.token_hex(8), "llm", 120, root),
    ]
    b = [
        _span(trace, shared, "llm", 110, root),
        _span(trace, secrets.token_hex(8), "llm", 130, root),
    ]
    assert _b_reads_then_a_commits(shared_engine, a, b, monkeypatch) == {"A": 1, "B": 2}
    with session_factory(shared_engine)() as session:
        run = session.get(Run, trace)
        assert run is not None
        assert (run.event_count, run.llm_calls, run.tokens_in, run.tokens_cache_read) == (
            4,
            3,
            300,
            120,
        )


@sqlite_only
def test_a_batch_that_lost_the_insert_of_a_new_run_is_redone(
    shared_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    trace, root = secrets.token_hex(16), secrets.token_hex(8)
    a = [_span(trace, root, "run", 100, root), _span(trace, secrets.token_hex(8), "llm", 110, root)]
    b = [_span(trace, root, "run", 100, root), _span(trace, secrets.token_hex(8), "llm", 120, root)]
    assert _b_reads_then_a_commits(shared_engine, a, b, monkeypatch) == {"A": 1, "B": 2}
    with session_factory(shared_engine)() as session:
        run = session.get(Run, trace)
        assert run is not None
        assert (run.event_count, run.llm_calls, run.tokens_in, run.start_time_ns) == (
            3,
            2,
            200,
            100,
        )


def test_concurrent_posts_of_one_new_run_never_5xx(shared_engine: Engine) -> None:
    app = create_app(shared_engine, Settings(api_key=KEY))
    headers = {"Authorization": f"Bearer {KEY}"}
    for _ in range(ROUNDS):
        trace = secrets.token_hex(16)
        batches = _batches(trace)

        def post(i: int, batches: list[list[dict[str, Any]]] = batches) -> int:
            client = TestClient(app, headers=headers)  # one client per thread
            return client.post("/v1/spans", json={"spans": batches[i]}).status_code

        assert _all_at_once(post) == [202] * THREADS
        _assert_stored(shared_engine, trace)


def test_concurrent_otlp_exports_of_one_new_run(shared_engine: Engine) -> None:
    app = create_app(shared_engine, Settings(api_key=KEY))
    headers = {"Authorization": f"Bearer {KEY}", "Content-Type": "application/json"}

    def otlp(spans: list[dict[str, Any]]) -> dict[str, Any]:
        def attr(key: str, value: Any) -> dict[str, Any]:
            v = {"intValue": str(value)} if isinstance(value, int) else {"stringValue": value}
            return {"key": key, "value": v}

        out = [
            {
                "traceId": s["trace_id"],
                "spanId": s["span_id"],
                **({"parentSpanId": s["parent_span_id"]} if s.get("parent_span_id") else {}),
                "name": s["name"],
                "startTimeUnixNano": str(s["start_time_ns"]),
                "endTimeUnixNano": str(s["end_time_ns"]),
                "status": {"code": 1},
                "attributes": [attr(k, v) for k, v in s["attributes"].items()],
            }
            for s in spans
        ]
        return {"resourceSpans": [{"scopeSpans": [{"spans": out}]}]}

    for _ in range(ROUNDS):
        trace = secrets.token_hex(16)
        bodies = [otlp(b) for b in _batches(trace)]

        def post(i: int, bodies: list[dict[str, Any]] = bodies) -> int:
            client = TestClient(app, headers=headers)
            return client.post("/v1/traces", json=bodies[i]).status_code

        assert _all_at_once(post) == [200] * THREADS
        _assert_stored(shared_engine, trace)


def _conflict() -> IntegrityError:
    return IntegrityError("INSERT INTO runs", {}, Exception("UNIQUE constraint failed: runs.id"))


def test_a_collision_is_rolled_back_and_the_batch_redone(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = service._ingest_once
    calls = []

    def collide_once(session: Any, spans: Any, roots: Any) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            real(session, spans, roots)  # writes into the transaction, then loses
            raise _conflict()
        return real(session, spans, roots)

    monkeypatch.setattr(service, "_ingest_once", collide_once)
    trace = secrets.token_hex(16)
    resp = client.post("/v1/spans", json={"spans": _batches(trace)[0]})
    assert resp.status_code == 202 and len(calls) == 2
    run = client.get(f"/v1/runs/{trace}").json()
    assert (run["event_count"], run["tokens_in"], run["tokens_cache_read"]) == (2, 100, 40)


def test_a_conflict_that_persists_is_503_with_retry_after(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def always(session: Any, spans: Any, roots: Any) -> list[str]:
        calls.append(1)
        raise _conflict()

    monkeypatch.setattr(service, "_ingest_once", always)
    trace = secrets.token_hex(16)
    resp = client.post("/v1/spans", json={"spans": _batches(trace)[0]})
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "1"
    assert "retry later" in resp.json()["detail"]
    assert len(calls) == service.INGEST_ATTEMPTS
    assert client.get(f"/v1/runs/{trace}").status_code == 404  # nothing half-stored


def test_otlp_conflict_that_persists_is_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "_ingest_once", lambda *a: (_ for _ in ()).throw(_conflict()))
    body = {"resourceSpans": [{"scopeSpans": [{"spans": [{
        "traceId": "a" * 32, "spanId": "b" * 16, "name": "s",
        "startTimeUnixNano": "1", "endTimeUnixNano": "2",
    }]}]}]}  # fmt: skip
    resp = client.post("/v1/traces", json=body, headers={"Content-Type": "application/json"})
    assert resp.status_code == 503 and resp.headers["Retry-After"]


def test_other_database_errors_are_not_retried(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def locked(session: Any, spans: Any, roots: Any) -> list[str]:
        calls.append(1)
        raise OperationalError("INSERT", {}, Exception("database is locked"))

    monkeypatch.setattr(service, "_ingest_once", locked)
    resp = client.post("/v1/spans", json={"spans": _batches(secrets.token_hex(16))[0]})
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "2"  # the lock handler
    assert len(calls) == 1  # the busy timeout already waited; not re-run here


def test_retryable_conflicts() -> None:
    class PgError(Exception):
        def __init__(self, sqlstate: str) -> None:
            self.sqlstate = sqlstate

    assert service.is_retryable_conflict(_conflict())
    assert service.is_retryable_conflict(OperationalError("x", {}, PgError("40P01")))
    assert service.is_retryable_conflict(OperationalError("x", {}, PgError("40001")))
    assert not service.is_retryable_conflict(OperationalError("x", {}, PgError("08006")))
    assert not service.is_retryable_conflict(OperationalError("x", {}, Exception("locked")))
