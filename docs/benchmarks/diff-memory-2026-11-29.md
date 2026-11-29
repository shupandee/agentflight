# Server memory for run diffs, 2026-11-29 (one machine)

Measured before setting the server's diff defaults (PR 2 of the run diff design,
`docs/design/run-diff-export.md`). Produced by:

    python scripts/bench_diff_memory.py \
        --postgres "postgresql+psycopg://agentflight@/afbench?host=/workspace/af-pg&port=55432" \
        --json docs/benchmarks/diff-memory-2026-11-29.json

Each row: two runs written through the server's ingest code, a base run and a head run in
which every 10th tool result differs, then one diff through the endpoint's code path
(`service.diff_stored_runs`: limit checks in SQL, both runs loaded with payloads,
`diff_runs` with the library's difflib caps, then the JSON response body built) in a fresh
process. "Peak memory added" is the process's peak resident set minus its resident set
just before the diff, so it is what one diff adds to a server process. Postgres 17 ran on
the same machine.

## Server memory for one run diff (one machine)

- Machine: Linux 6.12.113+ (x86_64), Intel(R) Xeon(R) Processor, 8 CPUs, 15.6 GiB RAM
- Python: CPython 3.13.5
- Packages: agentflight 0.3.0, SQLAlchemy 2.1.9
- 3 fresh process(es) per row; median and maximum shown

| Backend | Spans per run | Stored chars per run (library) | Same, as the server limit counts it | Peak memory added (median / max) | Time per diff (median) | Response body |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite | 1,001 | 8,285,900 | 8,504,986 | 35.8 / 35.9 MiB | 237.4 ms | 2.4 MiB |
| SQLite | 1,001 | 16,674,900 | 16,996,986 | 59.8 / 60.1 MiB | 329.0 ms | 4.1 MiB |
| SQLite | 1,001 | 33,451,900 | 33,980,986 | 108.1 / 108.1 MiB | 514.6 ms | 7.2 MiB |
| SQLite | 1,001 | 67,005,900 | 67,949,986 | 204.7 / 204.8 MiB | 884.4 ms | 13.4 MiB |
| SQLite | 10,001 | 988,900 | 2,158,986 | 87.5 / 87.5 MiB | 2,387.6 ms | 2.7 MiB |
| SQLite | 10,001 | 15,758,900 | 17,118,986 | 132.5 / 132.6 MiB | 2,640.6 ms | 6.6 MiB |
| SQLite | 10,001 | 32,538,900 | 34,098,986 | 180.8 / 180.9 MiB | 2,856.8 ms | 9.8 MiB |
| SQLite | 10,001 | 66,088,900 | 68,068,986 | 276.9 / 276.9 MiB | 3,221.6 ms | 16.2 MiB |
| Postgres | 1,001 | 8,285,900 | 8,504,986 | 33.5 / 33.6 MiB | 306.5 ms | 2.4 MiB |
| Postgres | 1,001 | 16,674,900 | 16,996,986 | 57.9 / 57.9 MiB | 467.7 ms | 4.1 MiB |
| Postgres | 1,001 | 33,451,900 | 33,980,986 | 105.9 / 106.1 MiB | 829.4 ms | 7.2 MiB |
| Postgres | 1,001 | 67,005,900 | 67,949,986 | 202.5 / 202.5 MiB | 1,488.1 ms | 13.4 MiB |
| Postgres | 10,001 | 988,900 | 2,158,986 | 91.6 / 91.7 MiB | 2,580.8 ms | 2.7 MiB |
| Postgres | 10,001 | 15,758,900 | 17,118,986 | 133.9 / 134.0 MiB | 2,991.9 ms | 6.6 MiB |
| Postgres | 10,001 | 32,538,900 | 34,098,986 | 182.2 / 182.3 MiB | 3,216.9 ms | 9.8 MiB |
| Postgres | 10,001 | 66,088,900 | 68,068,986 | 278.4 / 278.4 MiB | 3,844.0 ms | 16.2 MiB |

## What this shows (on this machine)

- Memory grows by about 3 bytes of resident memory per added stored character (per run
  pair: 16 Mi to 32 Mi per run added about 48 MiB), on top of a per-span cost: two 64 Mi runs (the library's `max_chars`) added
  about 203 to 205 MiB with 1,001 spans and about 277 to 278 MiB with 10,001 spans, SQLite
  and Postgres alike.
- 10,001 short spans per side cost about 88 to 92 MiB and 2.4 to 2.6 s; most of that time
  is loading and validating 20,002 events, not difflib.
- The JSON response is much smaller than the runs (at most 16.2 MiB here), because only
  changed values and capped text diffs are returned.
- The server counts characters with one SQL sum over the stored JSON text, before loading
  anything. That count includes JSON keys, quotes and escapes, so it is above the library's
  `stored_size`: by 1.4% to 2.6% for the 1,001-span runs, 3.0% to 8.6% for the larger
  10,001-span runs, and 2.2x for the 10,001 short-span run, where keys dominate. The server limit is therefore a little
  stricter than the same number given to the library.

## Server defaults chosen from this

| Setting | Default | Measured cost at the default |
| --- | ---: | --- |
| `AGENTFLIGHT_MAX_DIFF_SPANS` | 10,000 | same as the library's `max_spans` |
| `AGENTFLIGHT_MAX_DIFF_CHARS` | 32 Mi (33,554,432) | runs a little over this (33.98M and 34.10M by the server's count) added about 106 to 108 MiB (1,001 spans) and 181 to 182 MiB (10,001 spans) per diff |
| `AGENTFLIGHT_MAX_CONCURRENT_DIFFS` | 2 | at most about 365 MiB added by diffs running at once at the 32 Mi default (2 x 182 MiB), against about 557 MiB at 64 Mi |

The server's character default is half the library's 64 Mi: the library default is kept
for scripts and the CLI with saved runs, where the caller owns the memory, while a server
runs diffs on behalf of anyone with read permission. Diffs over the concurrency limit get
429 with `Retry-After: 2` immediately; nothing queues. (Updated after review: the
viewer's pair panel now loads only its two spans and takes no slot.)

Notes added after the PR 2 review:

- The 10,001-span rows are one span over the default `AGENTFLIGHT_MAX_DIFF_SPANS`
  (10,000), and the "32 Mi" rows slightly over 32 Mi by the server's count, so the server
  would refuse them with 413; they bound the worst case accepted at the defaults from
  just above.
- These figures are per diff in one process. Diffs now run in worker processes (one per
  slot, see `diff-ingest-2026-11-29.md`), each about 80 MiB resident after imports on
  this machine before a diff adds the figures above. All limits are per server process:
  `N` server workers allow `N × 2` diffs and `N ×` this memory.

Peak resident memory is what the process needed; CPython may keep some of it after the
diff instead of returning it to the operating system.
