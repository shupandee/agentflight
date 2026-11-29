"""Span ingest latency while worst-case run diffs run on the same server (one machine).

    python scripts/bench_diff_ingest.py                     # SQLite in a temp dir
    python scripts/bench_diff_ingest.py --postgres URL      # also Postgres (data is wiped)
    python scripts/bench_diff_ingest.py --quick             # tiny sizes, for a smoke check

Method
------
Two runs of 10,000 spans (the server's default span limit) are written as in
``bench_diff_memory.py`` (every 10th tool result of the head differs), sized just under
the server's default ``AGENTFLIGHT_MAX_DIFF_CHARS`` (32 Mi characters of stored JSON per
run, as the server counts it). A real server is then started (``uvicorn
agentflight.server.main:app``, one worker, default settings, so diffs run in worker
processes; ``--diff-in-thread`` runs them on a server thread) and a client sends
``POST /v1/spans`` requests one after another, each a new 20-span run with
1,000-character tool results, timing each request:

1. **baseline**: nothing else running;
2. **under diff**: two threads keep ``GET /v1/runs/{base}/diff/{head}`` running back to
   back, so both diff slots (``AGENTFLIGHT_MAX_CONCURRENT_DIFFS=2``) are busy the whole
   time.

Reported: p50, p99 and maximum ingest latency per phase, the diffs completed during the
second phase and their median time, and the time of a run diffed with itself.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import socket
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
from bench_diff_memory import BASE_ID, HEAD_ID, machine_info, populate

ROOT = Path(__file__).resolve().parents[1]
KEY = "bench-key-0123456789abcdef0123456789abcdef"
LIMIT = 32 * 1024 * 1024


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _batch(spans: int, chars: int) -> list[dict[str, Any]]:
    trace = secrets.token_hex(16)
    now = time.time_ns()
    root = secrets.token_hex(8)
    out: list[dict[str, Any]] = [
        {
            "trace_id": trace,
            "span_id": root,
            "name": "run:ingest-bench",
            "start_time_ns": now,
            "end_time_ns": now + 10_000_000,
            "status": "ok",
            "attributes": {"agentflight.kind": "run", "agentflight.run.name": "ingest-bench"},
        }
    ]
    for i in range(spans - 1):
        out.append(
            {
                "trace_id": trace,
                "span_id": secrets.token_hex(8),
                "parent_span_id": root,
                "name": "tool:read",
                "start_time_ns": now + 1_000 * (i + 1),
                "end_time_ns": now + 1_000 * (i + 1) + 500,
                "status": "ok",
                "attributes": {
                    "agentflight.kind": "tool",
                    "agentflight.tool.name": "read",
                    "agentflight.tool.args": json.dumps({"i": i}),
                    "agentflight.tool.result": "x" * chars,
                },
            }
        )
    return out


def _pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered)) - 1))]


def _ingest(endpoint: str, n: int, spans: int, chars: int) -> list[float]:
    headers = {"Authorization": f"Bearer {KEY}"}
    out = []
    with httpx.Client(base_url=endpoint, headers=headers, timeout=60) as c:
        for _ in range(n):
            body = {"spans": _batch(spans, chars)}
            t0 = time.perf_counter()
            resp = c.post("/v1/spans", json=body)
            out.append((time.perf_counter() - t0) * 1000)
            if resp.status_code != 202:
                raise RuntimeError(f"ingest failed: HTTP {resp.status_code} {resp.text[:200]}")
    return out


def _diff_loop(endpoint: str, stop: threading.Event, times: list[float], codes: list[int]) -> None:
    headers = {"Authorization": f"Bearer {KEY}"}
    with httpx.Client(base_url=endpoint, headers=headers, timeout=300) as c:
        while not stop.is_set():
            t0 = time.perf_counter()
            resp = c.get(f"/v1/runs/{BASE_ID}/diff/{HEAD_ID}")
            codes.append(resp.status_code)
            if resp.status_code == 200:
                times.append((time.perf_counter() - t0) * 1000)
            else:
                time.sleep(0.05)


def run_backend(name: str, url: str, args: argparse.Namespace) -> dict[str, Any]:
    spans, chars = (199, 200_000) if args.quick else (9_999, args.diff_chars)
    size, sql_chars = populate(url, spans, chars)
    if sql_chars > LIMIT:
        raise SystemExit(f"runs too large for the server default: {sql_chars} > {LIMIT}")
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {**os.environ, "AGENTFLIGHT_DATABASE_URL": url, "AGENTFLIGHT_API_KEY": KEY}
    for k in ("AGENTFLIGHT_AUTH_DISABLED", "AGENTFLIGHT_API_KEYS"):
        env.pop(k, None)
    env["AGENTFLIGHT_DIFF_PROCESSES"] = "false" if args.diff_in_thread else "true"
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
        n = 20 if args.quick else args.requests
        _ingest(endpoint, 10, args.batch, args.chars)  # warm-up
        baseline = _ingest(endpoint, n, args.batch, args.chars)
        stop = threading.Event()
        diff_times: list[float] = []
        codes: list[int] = []
        threads = [
            threading.Thread(target=_diff_loop, args=(endpoint, stop, diff_times, codes))
            for _ in range(2)
        ]
        for t in threads:
            t.start()
        time.sleep(0.5)  # both diffs in flight
        under = _ingest(endpoint, n, args.batch, args.chars)
        # keep going until at least one diff has finished per thread
        while len(diff_times) < 2:
            if len(codes) - len(diff_times) > 20:
                stop.set()
                raise RuntimeError(f"diffs failing: HTTP {sorted(set(codes))}")
            time.sleep(0.05)
        stop.set()
        for t in threads:
            t.join()
        headers = {"Authorization": f"Bearer {KEY}"}
        self_times = []
        for _ in range(5):
            t0 = time.perf_counter()
            r = httpx.get(
                f"{endpoint}/v1/runs/{BASE_ID}/diff/{BASE_ID}", headers=headers, timeout=60
            )
            self_times.append((time.perf_counter() - t0) * 1000)
            assert r.status_code == 200 and r.json()["status"] == "same"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    return {
        "backend": name,
        "spans": spans + 1,
        "stored_chars": size,
        "sql_chars": sql_chars,
        "baseline_ms": baseline,
        "under_diff_ms": under,
        "diff_ms": diff_times,
        "diff_codes": codes,
        "self_diff_ms": self_times,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--postgres", help="also measure on this Postgres URL (data is wiped)")
    parser.add_argument("--requests", type=int, default=2_000, help="ingest requests per phase")
    parser.add_argument("--batch", type=int, default=20, help="spans per ingest request")
    parser.add_argument("--chars", type=int, default=1_000, help="tool result characters")
    parser.add_argument(
        "--diff-chars",
        type=int,
        default=30 * 1024 * 1024,
        help="target stored characters per diffed run (library count)",
    )
    parser.add_argument(
        "--diff-in-thread",
        action="store_true",
        help="run diffs on a server thread (AGENTFLIGHT_DIFF_PROCESSES=false), as before "
        "worker processes",
    )
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        backends = [("SQLite", f"sqlite:///{tmp}/ingest.db")]
        if args.postgres:
            backends.append(("Postgres", args.postgres))
        for name, url in backends:
            rows.append(run_backend(name, url, args))
    info = machine_info()
    print("## Span ingest latency while run diffs run (one machine)\n")
    print("\n".join(info))
    print(
        f"- POST /v1/spans: {args.batch} spans per request, sent one after another; one "
        "uvicorn worker, default settings; diffs run "
        + (
            "on a server thread (AGENTFLIGHT_DIFF_PROCESSES=false)"
            if args.diff_in_thread
            else "in worker processes (the default)"
        )
        + "\n"
    )
    print(
        "| Backend | Diffed runs (spans, stored chars as the server counts) | Phase | "
        "Requests | p50 | p99 | Max |"
    )
    print("| --- | --- | --- | ---: | ---: | ---: | ---: |")
    for r in rows:
        runs = f"{r['spans']:,} spans, {r['sql_chars']:,} chars"
        for phase, key in (("baseline", "baseline_ms"), ("2 diffs running", "under_diff_ms")):
            v = r[key]
            print(
                f"| {r['backend']} | {runs} | {phase} | {len(v)} | {_pct(v, 0.5):,.1f} ms "
                f"| {_pct(v, 0.99):,.1f} ms | {max(v):,.1f} ms |"
            )
    print()
    print(
        "| Backend | Diffs completed during the run | Median per diff (2 at once) | "
        "Non-200 answers | Same run diffed with itself (median of 5) |"
    )
    print("| --- | ---: | ---: | ---: | ---: |")
    for r in rows:
        bad = sum(1 for c in r["diff_codes"] if c != 200)
        print(
            f"| {r['backend']} | {len(r['diff_ms'])} | "
            f"{statistics.median(r['diff_ms']):,.0f} ms | {bad} | "
            f"{statistics.median(r['self_diff_ms']):,.1f} ms |"
        )
    if args.json:
        args.json.write_text(json.dumps({"machine": info, "rows": rows}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
