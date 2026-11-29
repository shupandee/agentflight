# Import into SQLite: write lock and ingest (2026-11-29, one machine)

Two scripts, methods in their docstrings. Runs are tool spans with 3,000-character
results (as the export benchmark), exported with `agentflight-server export` and imported
with the importer's default settings into a fresh SQLite file. Raw numbers:
`import-lock-2026-11-29.json`, `import-ingest-2026-11-29.json`,
`import-ingest-503-2026-11-29.json`.

- Machine: Linux 6.12.113+ (x86_64), Intel(R) Xeon(R) Processor, 8 CPUs, 15.6 GiB RAM
- Python: CPython 3.13.5
- Packages: agentflight 0.3.0 (working tree), SQLAlchemy 2.1.9

## Write lock per run (`scripts/bench_import_lock.py`, WAL)

An import writes each run in one transaction, so other writers wait for it. Timed from
the last read before the run's first write to its commit (insert, totals, read-back hash).

| Spans | Bundle | Import (whole) | Write lock | of which read-back hash |
| --- | --- | --- | --- | --- |
| 10,000 | 33 MiB | 2.0 s | 0.61 s | 0.26 s |
| 30,000 | 98 MiB | 6.0 s | 1.87 s | 0.78 s |
| 50,000 | 164 MiB | 9.5 s | 3.00 s | 1.27 s |
| 100,000 | 327 MiB | 19.2 s | 6.18 s | 2.61 s |

About 18 ms per MiB of bundle here. The server's SQLite busy timeout is 5 s.

## Ingest during a 100,000-span import (`scripts/bench_import_ingest.py`)

A real server (uvicorn, one worker, default settings) on the target file; a client sends
20-span `POST /v1/spans` batches one after another, alone (200 requests), then while
`agentflight-server import` writes the 327 MiB bundle into the same file.

| Journal mode | Dry run | Import alone | Import under ingest | Ingest p50 / p99 / max, alone | Ingest p50 / p99 / max, during import | Failed during import |
| --- | --- | --- | --- | --- | --- | --- |
| `wal` (default) | 13.4 s | 20.6 s | 20.4 s | 6 / 11 / 35 ms | 6 / 22 / 5,013 ms (1,997 requests) | **2**: one `500`, one failed connection |
| `delete` | 13.5 s | 20.7 s | 21.1 s | 9 / 12 / 28 ms | 8 / 14 / 5,014 ms (1,648 requests) | **2**: one `500`, one failed connection |
| `wal`, after ingest answers `503` when locked | 14.2 s | 21.0 s | 20.2 s | 6 / 10 / 19 ms | 6 / 13 / 5,014 ms (2,039 requests) | **1**: a `503` with `Retry-After` (the SDK retries or spools it) |

**Reading:** WAL doesn't help here: SQLite has one writer at a time in every mode, and a
100,000-span run holds the lock for about 6 s, past the 5 s busy timeout, so ingest
requests that arrive during it fail. Runs up to about 50,000 such spans (3.0 s) stayed
under it. From this:

- `AGENTFLIGHT_MAX_IMPORT_BYTES` (HTTP import, which runs inside the server) defaults to
  **128 MiB**, so no run in an HTTP import can be larger than that (about 2.3 s of write
  lock at the rate above).
- The CLI (default `--max-bytes` 4 GiB) documents it: import very large runs into SQLite
  with the server stopped, or use Postgres.

After ingest started answering `503` with `Retry-After` for `database is locked` (same
PR), the same run of the script saw one request that waited out the busy timeout, and it
got `503` instead of a `500` or a dropped connection; the SDK treats `503` as retryable.

Postgres wasn't measured here (row locks; an import doesn't block ingest of other runs).
