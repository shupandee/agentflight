"""Span ingest while a 100,000-span run is imported into SQLite (one machine).

    python scripts/bench_import_ingest.py               # 100,000 spans, wal
    python scripts/bench_import_ingest.py --quick       # tiny sizes, for a smoke check

Method
------
A source database gets one run of ``--spans`` spans (as ``bench_export_ingest.py``) and
is exported to a bundle with ``agentflight-server export``. Then, for each journal mode
(``AGENTFLIGHT_SQLITE_JOURNAL_MODE``):

1. ``agentflight-server import`` of the bundle into a fresh, migrated database is timed
   with nothing else running, and the same import with ``--dry-run``;
2. a real server (``uvicorn``, one worker, default settings) is started on another fresh
   database, and a client sends ``POST /v1/spans`` (20-span runs, 1,000-character tool
   results) one after another: ``--requests`` requests as a baseline, then for as long as
   ``agentflight-server import`` of the bundle into that database runs.

Reported: import time (alone, dry run, under ingest) and, per phase, the ingest p50, p99
and maximum latency and the failed requests (anything but 202; 0 is a failed connection).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_diff_ingest import KEY, _free_port
from bench_diff_memory import machine_info
from bench_export_ingest import RUN_ID, _ingest_until, _summary, populate

ROOT = Path(__file__).resolve().parents[1]


def _cli(url: str, *args: str) -> float:
    t0 = time.perf_counter()
    subprocess.run(
        [sys.executable, "-m", "agentflight.server.cli", *args],
        env={**os.environ, "AGENTFLIGHT_DATABASE_URL": url},
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    return (time.perf_counter() - t0) * 1000


def _fresh(url: str) -> None:
    _cli(url, "migrate")


def run_mode(mode: str, bundle: Path, args: argparse.Namespace, workdir: Path) -> dict[str, Any]:
    os.environ["AGENTFLIGHT_SQLITE_JOURNAL_MODE"] = mode
    alone_url = f"sqlite:///{workdir / f'alone-{mode}.db'}"
    _fresh(alone_url)
    dry_ms = _cli(alone_url, "import", str(bundle), "--dry-run")
    alone_ms = _cli(alone_url, "import", str(bundle))
    url = f"sqlite:///{workdir / f'target-{mode}.db'}"
    _fresh(url)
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
        baseline: list[tuple[float, int]] = []
        _ingest_until(endpoint, None, args.requests, baseline)
        under: list[tuple[float, int]] = []
        stop = threading.Event()
        t = threading.Thread(target=_ingest_until, args=(endpoint, stop, 0, under))
        t.start()
        time.sleep(0.2)
        try:
            import_ms = _cli(url, "import", str(bundle))
        finally:
            stop.set()
            t.join()
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    return {
        "journal_mode": mode,
        "spans": args.spans,
        "bundle_bytes": bundle.stat().st_size,
        "dry_run_ms": dry_ms,
        "import_alone_ms": alone_ms,
        "import_under_ingest_ms": import_ms,
        "baseline": _summary(baseline),
        "under_import": _summary(under),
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
        work = Path(tmp)
        source = f"sqlite:///{work / 'source.db'}"
        os.environ["AGENTFLIGHT_SQLITE_JOURNAL_MODE"] = "wal"
        populate(source, args.spans, args.span_chars)
        bundle = work / "run.afb.jsonl"
        _cli(source, "export", RUN_ID, "-o", str(bundle))
        for mode in args.modes.split(","):
            result = run_mode(mode.strip(), bundle, args, work)
            print(json.dumps(result), flush=True)
            results.append(result)
    if args.json:
        args.json.write_text(json.dumps({"machine": machine_info(), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
