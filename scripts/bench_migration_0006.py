"""Time migration 0006's batched cache-token backfill on a large database.

Builds a database at revision 0005 with ``--events`` events (default 1,000,000; llm, tool
and node spans with realistic payload sizes, most llm spans carrying cache sub-counts),
then runs ``alembic upgrade 0006`` while a writer and a reader hit the same database
every ``--probe-ms`` milliseconds, and reports:

* total upgrade time (DDL + backfill) and the backfill batches (count, size, durations).
  Each batch is one UPDATE in its own transaction; on SQLite that is how long the write
  lock is held at a time;
* the concurrent writer's and reader's latencies, i.e. whether they interleave between
  batches or wait for the whole backfill.

Numbers are from one machine; rerun on yours. The database is dropped at the end.

    python scripts/bench_migration_0006.py --url sqlite:////tmp/m6.db
    python scripts/bench_migration_0006.py --url postgresql+psycopg://user@host/db
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import random
import re
import statistics
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentflight.server.db import make_engine  # noqa: E402
from agentflight.server.models import Base  # noqa: E402

LOREM = "lorem ipsum dolor sit amet consectetur adipiscing elit sed do eiusmod tempor "


def text_of(n: int) -> str:
    return (LOREM * (n // len(LOREM) + 1))[:n]


def config(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", "agentflight.server:migrations")
    cfg.attributes["url"] = url
    return cfg


def drop_everything(engine: Engine) -> None:
    Base.metadata.drop_all(engine)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))


def stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    return {
        "count": len(ordered),
        "median_ms": round(statistics.median(ordered) * 1000, 2),
        "p95_ms": round(ordered[int(0.95 * (len(ordered) - 1))] * 1000, 2),
        "p99_ms": round(ordered[int(0.99 * (len(ordered) - 1))] * 1000, 2),
        "max_ms": round(ordered[-1] * 1000, 2),
        "sum_s": round(sum(ordered), 2),
    }


def seed(engine: Engine, events: int, per_run: int) -> tuple[int, int]:
    """Insert runs and events at revision 0005. Returns (llm events with cache keys, runs)."""
    rng = random.Random(6)
    llm_attrs_base = {
        "agentflight.llm.model": "claude-sonnet-4",
        "agentflight.llm.messages": json.dumps([{"role": "user", "content": text_of(1200)}]),
        "agentflight.llm.response": json.dumps(text_of(300)),
    }
    tool_attrs = json.dumps(
        {
            "agentflight.kind": "tool",
            "agentflight.tool.name": "Bash",
            "agentflight.tool.args": json.dumps({"cmd": text_of(200)}),
            "agentflight.tool.result": json.dumps(text_of(600)),
        }
    )
    node_attrs = json.dumps(
        {
            "agentflight.kind": "node",
            "agentflight.node.name": "step",
            "agentflight.node.input": json.dumps(text_of(300)),
        }
    )
    runs = max(1, events // per_run)
    with_cache = 0
    event_sql = text(
        "INSERT INTO events (span_id, run_id, parent_span_id, kind, name, status, "
        "start_time_ns, end_time_ns, attributes, span_events, tokens_in, tokens_out) "
        "VALUES (:sid, :rid, NULL, :kind, :kind, 'ok', :start, :end, :attrs, '[]', :ti, :to)"
    )
    run_sql = text(
        "INSERT INTO runs (id, name, status, metadata, event_count) "
        "VALUES (:id, 'bench', 'ok', '{}', :n)"
    )
    made = 0
    batch: list[dict[str, Any]] = []
    for r in range(runs):
        run_id = f"{r:032x}"
        n = per_run if r < runs - 1 else events - made
        with engine.begin() as conn:
            conn.execute(run_sql, {"id": run_id, "n": n})
        for i in range(n):
            roll = rng.random()
            ti = to = None
            if i == 0:
                kind, attrs = "run", json.dumps({"agentflight.kind": "run"})
            elif roll < 0.40:
                kind = "llm"
                ti, to = rng.randint(1_000, 80_000), rng.randint(50, 2_000)
                a = {"agentflight.kind": "llm", **llm_attrs_base}
                a["agentflight.llm.tokens_in"], a["agentflight.llm.tokens_out"] = ti, to
                if rng.random() < 0.85:
                    a["agentflight.llm.cache_read_tokens"] = int(ti * 0.9)
                    a["agentflight.llm.cache_write_tokens"] = int(ti * 0.03)
                    with_cache += 1
                attrs = json.dumps(a)
            elif roll < 0.85:
                kind, attrs = "tool", tool_attrs
            else:
                kind, attrs = "node", node_attrs
            batch.append(
                {
                    "sid": uuid.UUID(int=rng.getrandbits(128)).hex[:16],
                    "rid": run_id,
                    "kind": kind,
                    "start": i,
                    "end": i + 1,
                    "attrs": attrs,
                    "ti": ti,
                    "to": to,
                }
            )
            if len(batch) >= 10_000:
                with engine.begin() as conn:
                    conn.execute(event_sql, batch)
                batch = []
        made += n
    if batch:
        with engine.begin() as conn:
            conn.execute(event_sql, batch)
    return with_cache, runs


class Probe(threading.Thread):
    """Runs ``sql`` in its own short transaction every ``interval`` s; records latencies."""

    def __init__(self, url: str, sql: str, interval: float, write: bool) -> None:
        super().__init__(daemon=True)
        self.engine = make_engine(url)
        self.sql = sql
        self.interval = interval
        self.write = write
        self.samples: list[tuple[float, float]] = []  # (start time, latency)
        self.errors: list[str] = []
        self.stop = threading.Event()

    def run(self) -> None:
        n = 0
        while not self.stop.is_set():
            started = time.perf_counter()
            try:
                with self.engine.begin() as conn:
                    params = {"id": f"probe{os.getpid():08x}{n:019x}"[:32]} if self.write else {}
                    conn.execute(text(self.sql), params)
                self.samples.append((started, time.perf_counter() - started))
            except Exception as exc:  # a timeout (database is locked) counts as a failure
                self.errors.append(type(exc).__name__)
            n += 1
            self.stop.wait(self.interval)
        self.engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--events", type=int, default=1_000_000)
    parser.add_argument("--per-run", type=int, default=500)
    parser.add_argument("--probe-ms", type=float, default=50)
    parser.add_argument("--downgrade", action="store_true", help="also time 0006 -> 0005")
    parser.add_argument("--keep", action="store_true", help="don't drop the database")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()

    engine = make_engine(args.url)
    drop_everything(engine)
    cfg = config(args.url)
    logging.basicConfig(level=logging.WARNING)
    command.upgrade(cfg, "0005")

    t0 = time.perf_counter()
    with_cache, runs = seed(engine, args.events, args.per_run)
    seed_s = time.perf_counter() - t0
    if engine.dialect.name == "sqlite":
        db_bytes = Path(args.url.split("///", 1)[1]).stat().st_size
    else:
        with engine.connect() as conn:
            db_bytes = conn.execute(text("SELECT pg_database_size(current_database())")).scalar()

    batch_ms: dict[str, list[float]] = {"events": [], "runs": []}
    batch_at: list[float] = []
    summary: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            message = record.getMessage()
            found = re.match(r"(events|runs) batch \d+: ([0-9.]+) ms", message)
            if found:
                batch_ms[found.group(1)].append(float(found.group(2)) / 1000)
                batch_at.append(time.perf_counter())
            elif message.startswith("0006 backfill"):
                summary.append(message)

    mlog = logging.getLogger("agentflight.migrations.0006")
    mlog.setLevel(logging.DEBUG)
    mlog.addHandler(Capture())
    mlog.propagate = False

    interval = args.probe_ms / 1000
    writer = Probe(
        args.url,
        "INSERT INTO runs (id, name, status, metadata) VALUES (:id, 'probe', 'ok', '{}')",
        interval,
        write=True,
    )
    reader = Probe(args.url, "SELECT count(*) FROM runs WHERE status = 'running'", interval, False)
    writer.start()
    reader.start()
    time.sleep(0.5)
    t1 = time.perf_counter()
    command.upgrade(cfg, "0006")
    upgrade_s = time.perf_counter() - t1
    time.sleep(0.2)
    writer.stop.set()
    reader.stop.set()
    writer.join()
    reader.join()

    first, last = (min(batch_at), max(batch_at)) if batch_at else (t1, t1)
    during = [lat for start, lat in writer.samples if first <= start <= last]
    reads_during = [lat for start, lat in reader.samples if first <= start <= last]
    with engine.connect() as conn:
        filled = conn.execute(
            text("SELECT count(*) FROM events WHERE tokens_cache_read IS NOT NULL")
        ).scalar()
        run_totals = conn.execute(
            text("SELECT count(*) FROM runs WHERE tokens_cache_read IS NOT NULL")
        ).scalar()

    downgrade_s = None
    if args.downgrade:
        t2 = time.perf_counter()
        command.downgrade(cfg, "0005")
        downgrade_s = round(time.perf_counter() - t2, 2)

    import sqlite3

    import sqlalchemy

    result = {
        "dialect": engine.dialect.name,
        "server_version": ".".join(str(v) for v in (engine.dialect.server_version_info or ())),
        "sqlite_library": sqlite3.sqlite_version if engine.dialect.name == "sqlite" else None,
        "events": args.events,
        "runs": runs,
        "llm_events_with_cache_keys": with_cache,
        "db_bytes_before": db_bytes,
        "seed_s": round(seed_s, 1),
        "event_batch_size": 5000,
        "run_batch_size": 500,
        "upgrade_total_s": round(upgrade_s, 2),
        "backfill_window_s": round(last - first, 2),
        "event_batches": stats(batch_ms["events"]),
        "run_batches": stats(batch_ms["runs"]),
        "events_filled": filled,
        "runs_with_totals": run_totals,
        "writer_during_backfill": {**stats(during), "errors": writer.errors},
        "reader_during_backfill": {**stats(reads_during), "errors": reader.errors},
        "probe_interval_ms": args.probe_ms,
        "downgrade_s": downgrade_s,
        "migration_log": summary,
        "python": platform.python_version(),
        "sqlalchemy": sqlalchemy.__version__,
        "machine": f"{platform.machine()}, {os.cpu_count()} CPUs",
    }
    assert filled == with_cache, (filled, with_cache)
    print(json.dumps(result, indent=1))
    if args.json:
        args.json.write_text(json.dumps(result, indent=1) + "\n")
    if not args.keep:
        drop_everything(engine)
        if engine.dialect.name == "sqlite":
            engine.dispose()
            path = Path(args.url.split("///", 1)[1])
            for suffix in ("", "-wal", "-shm"):
                Path(f"{path}{suffix}").unlink(missing_ok=True)
    engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
