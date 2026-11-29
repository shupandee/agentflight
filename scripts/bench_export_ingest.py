"""Span ingest while a 100,000-span run is exported from SQLite (one machine).

    python scripts/bench_export_ingest.py                    # 100,000 spans, wal and delete
    python scripts/bench_export_ingest.py --modes delete     # one journal mode
    python scripts/bench_export_ingest.py --quick            # tiny sizes, for a smoke check

Method
------
For each SQLite journal mode (``AGENTFLIGHT_SQLITE_JOURNAL_MODE``), a fresh database file
is migrated and one run of ``--spans`` spans is written (tool spans with
``--span-chars``-character results, as ``bench_diff_ingest.py``). A real server is then
started (``uvicorn agentflight.server.main:app``, one worker, default settings) and a
client sends ``POST /v1/spans`` requests one after another, each a new 20-span run with
1,000-character tool results, timing each request and keeping its HTTP status:

1. **baseline**: nothing else running (``--requests`` requests);
2. **under export**: while ``GET /v1/runs/{id}/export`` of the big run streams to
   ``/dev/null`` (the client reads as fast as it can), until the export finishes.

The same export is also timed with no ingest running, and the time the export holds its
read transaction is taken from the server's code path in this process (``Export`` on the
same file, transaction start to commit).

Reported: export time and bytes, read-transaction time, and per phase the ingest p50,
p99 and maximum latency and the count of failed requests (anything but 202; 0 is a
failed connection).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_diff_ingest import KEY, _batch, _free_port, _pct
from bench_diff_memory import machine_info

ROOT = Path(__file__).resolve().parents[1]
RUN_ID = "e" * 32


def _big_run(spans: int, chars: int, start: int, count: int) -> list[Any]:
    from agentflight.server.schemas import SpanIn

    now = 1_700_000_000_000_000_000
    out: list[Any] = []
    for i in range(start, min(start + count, spans)):
        if i == 0:
            out.append(
                SpanIn(
                    trace_id=RUN_ID,
                    span_id="0" * 15 + "1",
                    name="run:export-bench",
                    start_time_ns=now,
                    end_time_ns=now + 10**12,
                    status="ok",
                    attributes={"agentflight.kind": "run", "agentflight.run.name": "export"},
                )
            )
            continue
        out.append(
            SpanIn(
                trace_id=RUN_ID,
                span_id=f"{i + 1:016x}",
                parent_span_id="0" * 15 + "1",
                name="tool:read",
                start_time_ns=now + i * 1000,
                end_time_ns=now + i * 1000 + 500,
                status="ok",
                attributes={
                    "agentflight.kind": "tool",
                    "agentflight.tool.name": "read",
                    "agentflight.tool.args": json.dumps({"i": i}),
                    "agentflight.tool.result": f"{i:08d}" + "x" * (chars - 8),
                },
            )
        )
    return out


def populate(url: str, spans: int, chars: int) -> int:
    from sqlalchemy.orm import Session

    from agentflight.server import service
    from agentflight.server.db import make_engine

    subprocess.run(
        [sys.executable, "-m", "agentflight.server.cli", "migrate"],
        env={**os.environ, "AGENTFLIGHT_DATABASE_URL": url},
        check=True,
        capture_output=True,
    )
    engine = make_engine(url)
    for start in range(0, spans, 2000):
        with Session(engine) as session:
            service.ingest_spans(session, _big_run(spans, chars, start, 2000))
    engine.dispose()
    return Path(url.removeprefix("sqlite:///")).stat().st_size


def read_transaction_ms(url: str) -> float:
    """Time the export holds its read transaction for the run, via the server's code."""
    from sqlalchemy import event

    from agentflight.server import export
    from agentflight.server.db import make_engine, session_factory

    engine = make_engine(url)
    marks: list[float] = []
    event.listen(engine, "begin", lambda conn: marks.append(time.perf_counter()))
    event.listen(engine, "commit", lambda conn: marks.append(time.perf_counter()))
    real = export.Export._read_run
    held: list[float] = []

    def timed(self: export.Export, run_id: str, spool: Any) -> bytes:
        t0 = time.perf_counter()
        line = real(self, run_id, spool)
        self.session.commit()
        held.append((time.perf_counter() - t0) * 1000)
        return line

    export.Export._read_run = timed  # type: ignore[method-assign]
    try:
        with session_factory(engine)() as session:
            for _ in export.Export(session, [RUN_ID]):
                pass
    finally:
        export.Export._read_run = real  # type: ignore[method-assign]
        engine.dispose()
    return held[0]


def _ingest_until(
    endpoint: str, stop: threading.Event | None, n: int, out: list[tuple[float, int]]
) -> None:
    headers = {"Authorization": f"Bearer {KEY}"}
    with httpx.Client(base_url=endpoint, headers=headers, timeout=60) as c:
        i = 0
        while (stop is None and i < n) or (stop is not None and not stop.is_set()):
            body = {"spans": _batch(20, 1000)}
            t0 = time.perf_counter()
            try:
                code = c.post("/v1/spans", json=body).status_code
            except httpx.TransportError:
                code = 0  # the connection failed (counted as a failed request)
            out.append(((time.perf_counter() - t0) * 1000, code))
            i += 1


def _export(endpoint: str) -> tuple[float, int]:
    headers = {"Authorization": f"Bearer {KEY}"}
    size = 0
    t0 = time.perf_counter()
    with httpx.stream(
        "GET", f"{endpoint}/v1/runs/{RUN_ID}/export", headers=headers, timeout=600
    ) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_raw():
            size += len(chunk)
    return (time.perf_counter() - t0) * 1000, size


def _summary(samples: list[tuple[float, int]]) -> dict[str, Any]:
    ms = [m for m, _ in samples]
    failed = [code for _, code in samples if code != 202]
    return {
        "requests": len(samples),
        "p50_ms": statistics.median(ms),
        "p99_ms": _pct(ms, 0.99),
        "max_ms": max(ms),
        "failed": len(failed),
        "failed_codes": sorted(set(failed)),
    }


def run_mode(mode: str, args: argparse.Namespace, workdir: Path) -> dict[str, Any]:
    url = f"sqlite:///{workdir / f'export-{mode}.db'}"
    os.environ["AGENTFLIGHT_SQLITE_JOURNAL_MODE"] = mode
    db_bytes = populate(url, args.spans, args.span_chars)
    held_ms = read_transaction_ms(url)
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {**os.environ, "AGENTFLIGHT_DATABASE_URL": url, "AGENTFLIGHT_API_KEY": KEY}
    for k in ("AGENTFLIGHT_AUTH_DISABLED", "AGENTFLIGHT_API_KEYS"):
        env.pop(k, None)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "agentflight.server.main:app",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            try:
                if httpx.get(f"{endpoint}/ready", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            raise RuntimeError("server did not become ready")
        warm: list[tuple[float, int]] = []
        _ingest_until(endpoint, None, 10, warm)
        alone_ms, bundle_bytes = _export(endpoint)
        baseline: list[tuple[float, int]] = []
        _ingest_until(endpoint, None, args.requests, baseline)
        under: list[tuple[float, int]] = []
        stop = threading.Event()
        t = threading.Thread(target=_ingest_until, args=(endpoint, stop, 0, under))
        t.start()
        time.sleep(0.2)
        export_ms, _ = _export(endpoint)
        stop.set()
        t.join()
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    return {
        "journal_mode": mode,
        "spans": args.spans,
        "db_bytes": db_bytes,
        "bundle_bytes": bundle_bytes,
        "read_transaction_ms": held_ms,
        "export_alone_ms": alone_ms,
        "export_under_ingest_ms": export_ms,
        "baseline": _summary(baseline),
        "under_export": _summary(under),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--spans", type=int, default=100_000)
    parser.add_argument("--span-chars", type=int, default=3_000)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--modes", default="wal,delete")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    if args.quick:
        args.spans, args.span_chars, args.requests = 2_000, 500, 20
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for mode in args.modes.split(","):
            result = run_mode(mode.strip(), args, Path(tmp))
            print(json.dumps(result), flush=True)
            results.append(result)
    if args.json:
        args.json.write_text(json.dumps({"machine": machine_info(), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
