# Ingest during a 100,000-span export on SQLite (2026-11-29, one machine)

`scripts/bench_export_ingest.py` (method in its docstring). One run of 100,000 tool spans
with 3,000-character results; a real server (uvicorn, one worker, default settings) on a
SQLite file; a client sends 20-span `POST /v1/spans` batches one after another, first
alone (200 requests), then while `GET /v1/runs/{id}/export` streams the big run. Raw
numbers: `export-ingest-2026-11-29.json`.

- Machine: Linux 6.12.113+ (x86_64), Intel(R) Xeon(R) Processor, 8 CPUs, 15.6 GiB RAM
- Python: CPython 3.13.5
- Packages: agentflight 0.3.0 (working tree), SQLAlchemy 2.1.9
- Database file: 406 MiB; bundle: 327 MiB

| Journal mode | Read transaction | Export alone | Export under ingest | Ingest p50 / p99 / max, alone | Ingest p50 / p99 / max, during export | Failed during export |
| --- | --- | --- | --- | --- | --- | --- |
| `delete` (rollback journal; the old default) | 7.4 s | 7.9 s | 9.0 s | 8 / 12 / 16 ms | 9 / 3,052 / 5,016 ms (130 requests) | **2**: one `500` (`database is locked` after the 5 s busy timeout), one failed connection |
| `wal` (new default) | 7.8 s | 8.1 s | 17.8 s | 6 / 11 / 13 ms | 8 / 34 / 80 ms (1,777 requests) | 0 |

**Reading:** with a rollback journal, the export's read transaction for one run (7.4 s
here, about 10x the 10,000-span measurement) holds SQLite's shared lock, every write
waits for it, and a write that waits longer than the 5 s busy timeout fails: ingest lost
spans. In WAL mode readers and the writer don't block each other: ingest kept going
throughout (no failures, max 80 ms). The export took longer while ingest ran (17.8 s vs
8.1 s) because both share the server process; it still finished with a consistent run.

From this, file SQLite databases now default to WAL (`AGENTFLIGHT_SQLITE_JOURNAL_MODE`,
`wal` by default; `delete`, `truncate` or `persist` restore a rollback journal).
