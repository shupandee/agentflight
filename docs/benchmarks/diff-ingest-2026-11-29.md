# Span ingest latency while run diffs run, 2026-11-29 (one machine)

Asked in the PR 2 review: does a worst-case diff stall recording? Produced by:

    python scripts/bench_diff_ingest.py --diff-in-thread --requests 400 \
        --postgres "postgresql+psycopg://agentflight@/afbench?host=/workspace/af-pg&port=55432"
    python scripts/bench_diff_ingest.py \
        --postgres "postgresql+psycopg://agentflight@/afbench?host=/workspace/af-pg&port=55432"

Two runs of 10,000 spans (the default `AGENTFLIGHT_MAX_DIFF_SPANS`), each holding
31,985,787 characters of stored JSON as the server counts it (just under the default
`AGENTFLIGHT_MAX_DIFF_CHARS`, 32 Mi = 33,554,432), every 10th tool result different. A real
server (`uvicorn`, one worker) takes `POST /v1/spans` requests one after another (20 spans,
1,000-character tool results each, a new run per request), first with nothing else
running, then while two client threads keep `GET /v1/runs/{base}/diff/{head}` running back
to back, so both diff slots are busy throughout. Postgres 17 ran on the same machine.
Raw latencies are in `diff-ingest-2026-11-29.json`.

## Before: diffs on a server thread

- Machine: Linux 6.12.113+ (x86_64), Intel(R) Xeon(R) Processor, 8 CPUs, 15.6 GiB RAM
- Python: CPython 3.13.5
- Packages: agentflight 0.3.0, SQLAlchemy 2.1.9
- POST /v1/spans: 20 spans per request, sent one after another; one uvicorn worker, default settings; diffs run on a server thread (AGENTFLIGHT_DIFF_PROCESSES=false)

| Backend | Diffed runs (spans, stored chars as the server counts) | Phase | Requests | p50 | p99 | Max |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SQLite | 10,000 spans, 31,985,787 chars | baseline | 400 | 7.7 ms | 16.0 ms | 34.8 ms |
| SQLite | 10,000 spans, 31,985,787 chars | 2 diffs running | 400 | 819.5 ms | 3,281.6 ms | 3,392.7 ms |
| Postgres | 10,000 spans, 31,985,787 chars | baseline | 400 | 7.9 ms | 35.1 ms | 57.2 ms |
| Postgres | 10,000 spans, 31,985,787 chars | 2 diffs running | 400 | 10.0 ms | 639.8 ms | 755.2 ms |

| Backend | Diffs completed during the run | Median per diff (2 at once) | Non-200 answers | Same run diffed with itself (median of 5) |
| --- | ---: | ---: | ---: | ---: |
| SQLite | 177 | 6,658 ms | 0 | 178.5 ms |
| Postgres | 16 | 7,499 ms | 0 | 156.9 ms |

A diff on a server thread holds the GIL for most of its 3 to 7 seconds (loading and
decoding JSON, matching, difflib), so ingest requests on the other threads waited:
Postgres p99 went from 35 ms to 640 ms. On SQLite the diff's long read also blocks the
writer (rollback journal), and p50 went to 820 ms with a p99 over 3 s. (The baseline
phases are 400 requests here, because the stalled phase takes minutes.)

## After: diffs in worker processes (the default)

- Machine: Linux 6.12.113+ (x86_64), Intel(R) Xeon(R) Processor, 8 CPUs, 15.6 GiB RAM
- Python: CPython 3.13.5
- Packages: agentflight 0.3.0, SQLAlchemy 2.1.9
- POST /v1/spans: 20 spans per request, sent one after another; one uvicorn worker, default settings; diffs run in worker processes (the default)

| Backend | Diffed runs (spans, stored chars as the server counts) | Phase | Requests | p50 | p99 | Max |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SQLite | 10,000 spans, 31,985,787 chars | baseline | 2000 | 8.0 ms | 17.6 ms | 64.0 ms |
| SQLite | 10,000 spans, 31,985,787 chars | 2 diffs running | 2000 | 7.8 ms | 61.4 ms | 106.5 ms |
| Postgres | 10,000 spans, 31,985,787 chars | baseline | 2000 | 8.7 ms | 18.6 ms | 63.8 ms |
| Postgres | 10,000 spans, 31,985,787 chars | 2 diffs running | 2000 | 11.2 ms | 20.2 ms | 39.0 ms |

| Backend | Diffs completed during the run | Median per diff (2 at once) | Non-200 answers | Same run diffed with itself (median of 5) |
| --- | ---: | ---: | ---: | ---: |
| SQLite | 12 | 3,176 ms | 0 | 115.8 ms |
| Postgres | 14 | 3,516 ms | 0 | 148.3 ms |

Diffs now run in spawned worker processes, one per diff slot, started on first use
(`AGENTFLIGHT_DIFF_PROCESSES`, default `true`). The server process only waits on the
result, so its event loop and GIL are free. On Postgres, ingest p50/p99 with two diffs
running is within a few milliseconds of the baseline. On SQLite p50 is unchanged and p99
rises from 18 ms to 61 ms (max 107 ms): the diff worker's reads still share SQLite's
single-writer file lock with ingest. That is left as is and documented (SQLite is the
single-machine/dev backend; WAL mode would likely remove it, not done here). Diffs
themselves got faster too (about 3.2 to 3.5 s instead of 6.7 to 7.5 s each, two at once),
since they no longer share one GIL.

"Same run diffed with itself" is the self-diff fast path (span ids and names only, no
payloads, no size count): about 116 to 148 ms for a 10,000-span run in the "after" table.

Each worker process is a separate Python interpreter: about 80 MiB resident after imports
on this machine, plus the per-diff peak from `diff-memory-2026-11-29.md` while a diff runs,
and a worker keeps its peak heap until it exits. Memory and concurrency limits are per
server process: `N` uvicorn/gunicorn workers allow `N × 2` diffs and `N ×` the memory.
