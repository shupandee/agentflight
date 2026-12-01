# Migration 0006 backfill on 1,000,000 events (2026-11-30, one machine)

`scripts/bench_migration_0006.py` (method in its docstring) builds a database at revision
`0005` with 1,000,000 events in 2,000 runs (40% `llm` spans with 1.2k-character messages,
85% of them carrying `cache_read_tokens` / `cache_write_tokens`; tool spans with
200/600-character args/results; node spans), then runs `alembic upgrade 0006` while a
writer (`INSERT INTO runs`, own short transaction) and a reader (`SELECT count(*) FROM
runs ...`) each hit the same database every 50 ms. Then `alembic downgrade 0005`. Raw
numbers: `migration-0006-backfill-2026-11-30.json`.

- Machine: Linux x86_64, Intel(R) Xeon(R) Processor, 8 CPUs, 15 GiB RAM
- Python: CPython 3.13.5, SQLAlchemy 2.1.9
- SQLite 3.46.1 (file database, the server's `make_engine`: WAL, 5 s busy timeout);
  PostgreSQL 17.12 (local)
- Database size before: 1.66 GB (SQLite), 1.64 GB (Postgres)

The backfill updates events in primary-key order, **5,000 events per UPDATE, one
transaction per UPDATE** (`BATCH`), then run totals 500 runs per UPDATE (`RUN_BATCH`). On
SQLite each UPDATE is how long the write lock is held at a time; between batches other
writers get in.

| | SQLite | Postgres 17 |
| --- | --- | --- |
| `upgrade 0006` total (DDL + backfill) | **10.99 s** | **30.48 s** |
| Event batches (5,000 events each) | 200 | 200 |
| Event batch duration, median / p95 / p99 / max | 47.8 / 70.5 / 96.1 / 121.3 ms | 61.2 / 452.3 / 480.4 / 975.8 ms |
| Run batches (500 runs each) | 5 | 6 |
| Run batch duration, median / max | 171.5 / 188.4 ms | 693.3 / 792.7 ms |
| Events backfilled (= events with cache keys) | 339,691 | 339,691 |
| Concurrent writer during the backfill: writes, median / p95 / p99 / max | 163, 1.72 / 36.2 / 180.1 / 745.3 ms, 0 errors | 548, 3.88 / 10.2 / 29.4 / 61.5 ms, 0 errors |
| Concurrent reader during the backfill: reads, median / p95 / max | 215, 0.26 / 0.37 / 1.23 ms, 0 errors | 591, 0.96 / 2.01 / 55.3 ms, 0 errors |
| `downgrade 0005` | 28.8 s (SQLite rebuilds both tables) | 0.02 s |

- **SQLite write lock:** at most 121 ms at a time for events (median 48 ms), 188 ms for
  run totals. Writers interleave between batches and none failed, but SQLite's busy
  handler polls with growing sleeps, so a writer can miss a few gaps: the worst write
  waited 745 ms (p99 180 ms), well under the 5 s busy timeout. Readers are never blocked
  (WAL).
- **Postgres:** UPDATEs take row locks only, so readers (MVCC) and writers to other rows
  aren't blocked: worst write 61 ms, worst read 55 ms while the backfill ran. Batches are
  slower than on SQLite here (JSONB values of the large attribute documents are
  detoasted to read two keys).
- The DDL is `ADD COLUMN` of nullable columns (no table rewrite on either database);
  nearly all of the time is the backfill.
