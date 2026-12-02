"""Span ingest throughput and latency with concurrent clients (one machine).

    python scripts/bench_ingest_concurrency.py                    # SQLite in a temp dir
    python scripts/bench_ingest_concurrency.py --postgres URL     # also Postgres (data is wiped)
    python scripts/bench_ingest_concurrency.py --compare 0.5.0=/tmp/v050/src   # vs another tree
    python scripts/bench_ingest_concurrency.py --quick            # tiny sizes, for a smoke check

Method
------
Requests are the ones of ``bench_diff_ingest.py``: ``POST /v1/spans`` with 20 spans (a run
span and 19 tool spans with 1,000-character results). For every repeat a fresh database is
created and a real server is started (``uvicorn agentflight.server.main:app``, one worker,
default settings). ``--compare LABEL=SRC`` also measures a server run from another source
tree (``PYTHONPATH=SRC``, e.g. a ``git worktree`` of a release), alternating the two
within every repeat so drift on the machine affects both alike. After
a warm-up, three phases of ``--requests`` requests each, timing every request:

1. **1 client**: one client, one request after another, each a new run;
2. **8 clients, different runs**: 8 threads at once, each request a new run;
3. **8 clients, same run**: 8 threads at once; the i-th request of every thread goes to the
   same run (the same run span, sent by all 8, plus 19 tool spans of its own), so 8 batches
   race to create each run.

Reported per phase: spans/s (spans in requests answered ``202``, divided by the phase's
wall time), p50 and p99 request latency, and requests not answered ``202``; with
``--repeats``, the median over repeats and the range. After phase 3 the stored event count
of every run is checked against the batches stored for it.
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
from collections import Counter
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_diff_ingest import KEY, _batch, _free_port, _pct
from bench_diff_memory import machine_info

ROOT = Path(__file__).resolve().parents[1]
CLIENTS = 8
PHASES = ("1 client", "8 clients, different runs", "8 clients, same run")


def _post(c: httpx.Client, body: dict[str, Any]) -> tuple[float, int]:
    t0 = time.perf_counter()
    try:
        code = c.post("/v1/spans", json=body).status_code
    except httpx.HTTPError:
        code = 0
    return (time.perf_counter() - t0) * 1000, code


def _phase(
    endpoint: str, clients: int, per_client: int, same_run: bool, spans: int, chars: int
) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {KEY}"}
    shared = [_batch(spans, chars) for _ in range(per_client)] if same_run else []
    samples: list[list[tuple[float, int]]] = [[] for _ in range(clients)]
    barrier = threading.Barrier(clients)

    def client(n: int) -> None:
        with httpx.Client(base_url=endpoint, headers=headers, timeout=60) as c:
            bodies = []
            for i in range(per_client):
                if same_run:
                    own = _batch(spans, chars)
                    run_span = shared[i][0]
                    tools = [{**s, "trace_id": run_span["trace_id"]} for s in own[1:]]
                    for s in tools:
                        s["parent_span_id"] = run_span["span_id"]
                    bodies.append({"spans": [run_span, *tools]})
                else:
                    bodies.append({"spans": _batch(spans, chars)})
            barrier.wait()
            for body in bodies:
                samples[n].append(_post(c, body))

    threads = [threading.Thread(target=client, args=(n,)) for n in range(clients)]
    for t in threads:
        t.start()
    t0 = time.perf_counter()  # threads build their bodies first, then start together
    for t in threads:
        t.join()
    wall = time.perf_counter() - t0
    flat = [s for per in samples for s in per]
    ok = sum(1 for _, code in flat if code == 202)
    result: dict[str, Any] = {
        "clients": clients,
        "requests": len(flat),
        "wall_s": wall,
        "spans_per_s": ok * spans / wall,
        "p50_ms": _pct([ms for ms, _ in flat], 0.5),
        "p99_ms": _pct([ms for ms, _ in flat], 0.99),
        "codes": dict(Counter(code for _, code in flat)),
    }
    if same_run:
        stored_batches: Counter[str] = Counter()
        for per in samples:
            for i, (_, code) in enumerate(per):
                if code == 202:
                    stored_batches[shared[i][0]["trace_id"]] += 1
        wrong = 0
        with httpx.Client(base_url=endpoint, headers=headers, timeout=60) as c:
            for i in range(per_client):
                trace = shared[i][0]["trace_id"]
                got = stored_batches[trace]
                want = 1 + (spans - 1) * got if got else 0
                r = c.get(f"/v1/runs/{trace}")
                have = r.json()["event_count"] if r.status_code == 200 else 0
                wrong += have != want
        result["runs_with_wrong_event_count"] = wrong
    return result


def run_once(url: str, src: str | None, args: argparse.Namespace) -> dict[str, Any]:
    from agentflight.server.db import make_engine
    from agentflight.server.models import Base

    engine = make_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    engine.dispose()
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {**os.environ, "AGENTFLIGHT_DATABASE_URL": url, "AGENTFLIGHT_API_KEY": KEY}
    for k in ("AGENTFLIGHT_AUTH_DISABLED", "AGENTFLIGHT_API_KEYS", "AGENTFLIGHT_ADMIN_API_KEY"):
        env.pop(k, None)
    if src:
        env["PYTHONPATH"] = str(Path(src).resolve())
    cmd = [sys.executable, "-m", "uvicorn", "agentflight.server.main:app", "--port", str(port)]
    proc = subprocess.Popen(
        [*cmd, "--log-level", "warning"],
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
        version = httpx.get(f"{endpoint}/health", timeout=5).json()["version"]
        n = args.requests
        _phase(endpoint, 1, 20, False, args.batch, args.chars)  # warm-up
        phases = [
            _phase(endpoint, 1, n, False, args.batch, args.chars),
            _phase(endpoint, CLIENTS, n // CLIENTS, False, args.batch, args.chars),
            _phase(endpoint, CLIENTS, n // CLIENTS, True, args.batch, args.chars),
        ]
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    return {"version": version, "phases": phases}


def _row(backend: str, label: str, phase: str, got: list[dict[str, Any]]) -> str:
    sps = [g["spans_per_s"] for g in got]
    p99 = [g["p99_ms"] for g in got]
    bad = sum(c for g in got for code, c in g["codes"].items() if int(code) != 202)
    return (
        f"| {backend} | {phase} | {label} | {statistics.median(sps):,.0f} "
        f"({min(sps):,.0f}-{max(sps):,.0f}) | "
        f"{statistics.median(g['p50_ms'] for g in got):,.1f} ms | "
        f"{statistics.median(p99):,.1f} ms ({min(p99):,.1f}-{max(p99):,.1f}) | {bad} |"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--postgres", help="also measure on this Postgres URL (data is wiped)")
    parser.add_argument("--requests", type=int, default=2_000, help="requests per phase")
    parser.add_argument("--batch", type=int, default=20, help="spans per request")
    parser.add_argument("--chars", type=int, default=1_000, help="tool result characters")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--compare",
        metavar="LABEL=SRC",
        action="append",
        default=[],
        help="also measure a server run from this source tree (PYTHONPATH), alternating; "
        "repeatable",
    )
    parser.add_argument("--label", help="name of this tree's version in the table")
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    if args.quick:
        args.requests, args.repeats = 40, 1
    versions: list[tuple[str | None, str | None]] = []
    for spec in args.compare:
        label, _, src = spec.partition("=")
        if not label or not src:
            parser.error("--compare needs LABEL=SRC")
        versions.append((label, src))
    versions.append((None, None))  # this tree, last; labelled from its /health version
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        urls: list[tuple[str, str | None]] = [("SQLite", None)]
        if args.postgres:
            urls.append(("Postgres", args.postgres))
        for backend, pg in urls:
            runs: dict[int, list[dict[str, Any]]] = {v: [] for v in range(len(versions))}
            for i in range(args.repeats):
                for v, (_, src) in enumerate(versions):
                    url = pg or f"sqlite:///{tmp}/ingest-{i}-{v}.db"
                    runs[v].append(run_once(url, src, args))
            for v, (label, src) in enumerate(versions):
                name = label or args.label or f"{runs[v][0]['version']} (this tree)"
                rows.append({"backend": backend, "label": name, "src": src, "runs": runs[v]})
    # the installed package's metadata says nothing about the trees measured: each row's
    # version is the server's /health answer
    info = [line for line in machine_info() if not line.startswith("- Packages:")]
    info.append(f"- SQLAlchemy {metadata.version('sqlalchemy')}")
    for r in rows:
        if r["backend"] == rows[0]["backend"]:
            src = r["src"] or "this tree"
            info.append(f"- {r['label']}: server reports {r['runs'][0]['version']} ({src})")
    print("## Span ingest with concurrent clients (one machine)\n")
    print("\n".join(info))
    print(
        f"- POST /v1/spans: {args.batch} spans per request, {args.requests} requests per "
        f"phase, {args.repeats} repeat(s), each a fresh database and server; one uvicorn "
        "worker, default settings\n"
    )
    print(
        "| Backend | Phase | Version | spans/s (median, range) | p50 (median) | "
        "p99 (median, range) | Not 202 |"
    )
    print("| --- | --- | --- | ---: | ---: | ---: | ---: |")
    for backend in dict.fromkeys(r["backend"] for r in rows):
        for p, phase in enumerate(PHASES):
            for r in rows:
                if r["backend"] == backend:
                    print(_row(backend, r["label"], phase, [run["phases"][p] for run in r["runs"]]))
    wrong = ", ".join(
        f"{r['backend']} {r['label']}: "
        f"{sum(run['phases'][2]['runs_with_wrong_event_count'] for run in r['runs'])}"
        for r in rows
    )
    print(f"\nPhase 3 runs whose stored event count doesn't match the batches stored: {wrong}")
    if args.json:
        args.json.write_text(json.dumps({"machine": info, "rows": rows}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
