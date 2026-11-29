"""How long an import holds SQLite's write lock for one run, by run size (one machine).

    python scripts/bench_import_lock.py                       # 10k, 30k, 50k, 100k spans
    python scripts/bench_import_lock.py --spans 2000          # a smoke check

For each size, a source database gets one run (tool spans with 3,000-character results,
as ``bench_export_ingest.py``), which is exported with ``agentflight-server export`` and
imported into a fresh, migrated database in this process. The write lock is timed from
the end of the span-id check (the last read before the run's first write) to the commit;
it includes inserting the run and its events, recomputing totals and reading the stored
copy back to compare its hash (also reported alone).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bench_diff_memory import machine_info
from bench_export_ingest import RUN_ID, populate


def _cli(url: str, *args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "agentflight.server.cli", *args],
        env={**os.environ, "AGENTFLIGHT_DATABASE_URL": url},
        check=True,
        capture_output=True,
    )


def measure(spans: int, chars: int, workdir: Path) -> dict[str, Any]:
    from sqlalchemy import event

    from agentflight.server import importer
    from agentflight.server.db import make_engine, session_factory
    from agentflight.server.settings import Settings

    source, target = f"sqlite:///{workdir / 's.db'}", f"sqlite:///{workdir / 't.db'}"
    populate(source, spans, chars)
    path = workdir / "run.afb.jsonl"
    _cli(source, "export", RUN_ID, "-o", str(path))
    _cli(target, "migrate")
    marks: dict[str, float] = {}
    hashes: list[float] = []
    real_clash, real_hash = importer._Writer._span_clash, importer.stored_hash

    def clash(self: Any, *a: Any) -> Any:
        result = real_clash(self, *a)
        marks["write_start"] = time.perf_counter()
        return result

    def stored_hash(session: Any, run_id: str) -> str | None:
        t0 = time.perf_counter()
        result = real_hash(session, run_id)
        hashes.append((time.perf_counter() - t0) * 1000)
        return result

    importer._Writer._span_clash = clash  # type: ignore[method-assign]
    importer.stored_hash = stored_hash
    engine = make_engine(target)
    event.listen(engine, "commit", lambda conn: marks.__setitem__("commit", time.perf_counter()))
    try:
        t0 = time.perf_counter()
        report = importer.import_bundle(
            session_factory(engine),
            importer.FileSource(path),
            settings=Settings(auth_disabled=True),
            limits=importer.ImportLimits(max_bytes=8 << 30, max_line_bytes=16 << 20, max_runs=10),
        )
        total = (time.perf_counter() - t0) * 1000
    finally:
        importer._Writer._span_clash = real_clash  # type: ignore[method-assign]
        importer.stored_hash = real_hash
        engine.dispose()
    assert report.runs[0].status == importer.IMPORTED, report.to_dict()
    return {
        "spans": spans,
        "bundle_bytes": path.stat().st_size,
        "import_ms": total,
        "write_lock_ms": (marks["commit"] - marks["write_start"]) * 1000,
        "read_back_hash_ms": hashes[-1],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--spans", default="10000,30000,50000,100000")
    parser.add_argument("--span-chars", type=int, default=3_000)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    os.environ.setdefault("AGENTFLIGHT_SQLITE_JOURNAL_MODE", "wal")
    results = []
    for spans in (int(s) for s in args.spans.split(",")):
        with tempfile.TemporaryDirectory() as tmp:
            result = measure(spans, args.span_chars, Path(tmp))
        print(json.dumps(result), flush=True)
        results.append(result)
    if args.json:
        args.json.write_text(json.dumps({"machine": machine_info(), "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
