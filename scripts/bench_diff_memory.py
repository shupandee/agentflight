"""Measure the server's memory and time for diffing two stored runs, on this machine.

    python scripts/bench_diff_memory.py                         # SQLite in a temp dir
    python scripts/bench_diff_memory.py --postgres URL          # also a Postgres database
    python scripts/bench_diff_memory.py --quick                 # tiny sizes, for a smoke check

Method
------
For each case, two runs are written to the database through the server's ingest code
(``service.ingest_spans``): a base run and a head run in which every 10th tool result is
different. Each run has a run span and N tool spans whose results are padded so the run
holds the target number of stored characters (``agentflight.diff.stored_size``; every
single attribute stays under the default 262,144-character ingest limit).

The diff then runs in a **fresh Python process** per measurement, through the same code
path as ``GET /v1/runs/{a}/diff/{b}`` (``service.diff_stored_runs``: limit checks in SQL,
both runs loaded with payloads, ``diff_runs`` with the library's difflib caps, then the
JSON response body built as the endpoint builds it). Memory is
the process's peak resident set (``VmHWM`` from ``/proc/self/status``) minus its resident
set just before the diff (after imports and the database connection), so it is what one
diff adds to a server process. Each case is measured ``--repeats`` times; the median and
maximum are shown. The machine, Python and package versions are printed; nothing is
estimated.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
from importlib import metadata
from pathlib import Path
from typing import Any

from agentflight import attributes as A
from agentflight.diff import DiffOptions, stored_size

BASE_ID = "b" * 32
HEAD_ID = "c" * 32


def _sid(n: int) -> str:
    return format(n, "016x")


def _spans(trace: str, spans: int, chars: int, changed: bool) -> list[Any]:
    from agentflight.server.schemas import SpanIn

    per_span = max(0, chars // max(spans, 1) - 120)
    out = [
        SpanIn(
            trace_id=trace,
            span_id=_sid(1),
            name="run:bench",
            start_time_ns=1,
            end_time_ns=10**12,
            status="ok",
            attributes={A.KIND: A.RUN, A.RUN_NAME: "bench", A.RUN_METADATA: "{}"},
        )
    ]
    for i in range(spans):
        edit = changed and i % 10 == 0
        lines = []
        remaining = per_span
        k = 0
        while remaining > 0:
            line = f"{i:06d}-{k:06d} " + "y" * 66 + (" z" if edit and k % 10 == 0 else "")
            lines.append(line[:remaining])
            remaining -= len(line) + 1
            k += 1
        out.append(
            SpanIn(
                trace_id=trace,
                span_id=_sid(i + 2),
                parent_span_id=_sid(1),
                name="tool:read",
                start_time_ns=1_000 * (i + 2),
                end_time_ns=1_000 * (i + 2) + 500,
                status="ok",
                attributes={
                    A.KIND: A.TOOL,
                    A.TOOL_NAME: "read",
                    A.TOOL_ARGS: json.dumps({"i": i}),
                    A.TOOL_RESULT: "\n".join(lines),
                },
            )
        )
    return out


def populate(url: str, spans: int, chars: int) -> tuple[int, int]:
    from sqlalchemy.orm import Session

    from agentflight.server import service
    from agentflight.server.db import make_engine
    from agentflight.server.models import Base

    engine = make_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    for trace, changed in ((BASE_ID, False), (HEAD_ID, True)):
        batch = _spans(trace, spans, chars, changed)
        for start in range(0, len(batch), 500):
            with Session(engine) as session:
                service.ingest_spans(session, batch[start : start + 500])
    with Session(engine) as session:
        detail = service.get_run(session, BASE_ID)
        assert detail is not None
        size = stored_size(detail.model_dump())
        sql_chars = service.stored_chars(session, BASE_ID)
    engine.dispose()
    return size, sql_chars


def _status(field: str) -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith(field + ":"):
            return int(line.split()[1]) * 1024
    raise RuntimeError(field)


def measure(url: str) -> dict[str, Any]:
    """Run in a fresh process: one diff through the server's code path."""
    from fastapi.responses import JSONResponse
    from sqlalchemy.orm import Session

    from agentflight.server import service
    from agentflight.server.db import make_engine

    engine = make_engine(url)
    opts = DiffOptions(max_spans=10**9, max_chars=10**12)
    with Session(engine) as session:
        session.execute(__import__("sqlalchemy").text("SELECT 1"))
        before = _status("VmRSS")
        t0 = time.perf_counter_ns()
        result = service.diff_stored_runs(session, BASE_ID, HEAD_ID, opts)
        body = JSONResponse(result.to_dict()).body  # what the endpoint sends
        ms = (time.perf_counter_ns() - t0) / 1e6
        peak = _status("VmHWM")
    return {
        "ms": ms,
        "peak_add_mib": (peak - before) / 2**20,
        "status": result.status,
        "pairs": len(result.pairs),
        "response_bytes": len(body),
    }


def machine_info() -> list[str]:
    cpu = platform.processor() or platform.machine()
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    mem = ""
    with contextlib.suppress(OSError):
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                mem = f", {int(line.split()[1]) / 2**20:.1f} GiB RAM"
    return [
        f"- Machine: {platform.system()} {platform.release()} ({platform.machine()}), {cpu}, "
        f"{os.cpu_count()} CPUs{mem}",
        f"- Python: {platform.python_implementation()} {platform.python_version()}",
        f"- Packages: agentflight {metadata.version('agentflight-sdk')}, "
        f"SQLAlchemy {metadata.version('sqlalchemy')}",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--measure", help=argparse.SUPPRESS)  # internal: child process
    parser.add_argument("--postgres", help="also measure on this Postgres URL (data is wiped)")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    if args.measure:
        print(json.dumps(measure(args.measure)))
        return 0
    mi = 2**20
    cases = (
        [(50, mi // 4)]
        if args.quick
        else [
            (1_000, 8 * mi),
            (1_000, 16 * mi),
            (1_000, 32 * mi),
            (1_000, 64 * mi),
            (10_000, 10_000 * 200),
            (10_000, 16 * mi),
            (10_000, 32 * mi),
            (10_000, 64 * mi),
        ]
    )
    repeats = 1 if args.quick else args.repeats
    rows: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        backends = [("SQLite", f"sqlite:///{tmp}/diff.db")]
        if args.postgres:
            backends.append(("Postgres", args.postgres))
        for backend, url in backends:
            for spans, chars in cases:
                size, sql_chars = populate(url, spans, chars)
                samples = []
                for _ in range(repeats):
                    proc = subprocess.run(
                        [sys.executable, __file__, "--measure", url],
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    samples.append(json.loads(proc.stdout.strip().splitlines()[-1]))
                rows.append(
                    {
                        "backend": backend,
                        "spans": spans + 1,
                        "stored_chars": size,
                        "sql_chars": sql_chars,
                        "samples": samples,
                    }
                )
    info = machine_info()
    print("## Server memory for one run diff (one machine)\n")
    print("\n".join(info))
    print(f"- {repeats} fresh process(es) per row; median and maximum shown\n")
    print(
        "| Backend | Spans per run | Stored chars per run (library) "
        "| Same, as the server limit counts it | Peak memory added (median / max) "
        "| Time per diff (median) | Response body |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in rows:
        mem = [s["peak_add_mib"] for s in r["samples"]]
        ms = [s["ms"] for s in r["samples"]]
        print(
            f"| {r['backend']} | {r['spans']:,} | {r['stored_chars']:,} | {r['sql_chars']:,} "
            f"| {statistics.median(mem):,.1f} / {max(mem):,.1f} MiB "
            f"| {statistics.median(ms):,.1f} ms "
            f"| {r['samples'][0]['response_bytes'] / 2**20:,.1f} MiB |"
        )
    if args.json:
        args.json.write_text(
            json.dumps({"machine": info, "repeats": repeats, "rows": rows}, indent=2)
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
