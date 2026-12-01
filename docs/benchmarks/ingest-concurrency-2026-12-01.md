# Span ingest with concurrent clients, 0.5.0 vs the 0.5.1 race fix (one machine, 2026-12-01)

`scripts/bench_ingest_concurrency.py`: `POST /v1/spans` with 20 spans per request (a run
span and 19 tool spans with 1,000-character results, as `bench_diff_ingest.py`), 2,000
requests per phase, 5 repeats, each a fresh database and server (`uvicorn
agentflight.server.main:app`, one worker, default settings). The versions run alternately
within every repeat. spans/s counts spans in requests answered `202`; "Not 202" sums the
other answers over the 5 repeats (all `500` on 0.5.0: the unique-key race).

- Machine: Linux 6.12.113+ (x86_64), Intel Xeon, 8 CPUs, 15.6 GiB RAM, shared with other
  workloads (another process used 2-3 CPUs during part of run 1)
- CPython 3.12.15, SQLAlchemy 2.1.9, Postgres 17.12 on the same machine
- 0.5.0: `f25434e` (`v0.5.0`) from a `git worktree`; fix branch: `fix/ingest-race-0.5.1`
  before the version bump (its server reports 0.5.0)

## Run 1: SQLite and Postgres

```
python scripts/bench_ingest_concurrency.py --repeats 5 --label "fix branch" \
  --compare 0.5.0=<worktree>/src --postgres <scratch database URL>
```

| Backend | Phase | Version | spans/s (median, range) | p50 (median) | p99 (median, range) | Not 202 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SQLite | 1 client | 0.5.0 | 2,830 (2,708-2,920) | 6.6 ms | 13.1 ms (11.8-16.2) | 0 |
| SQLite | 1 client | fix branch | 2,745 (2,540-2,768) | 6.8 ms | 13.5 ms (12.6-16.5) | 0 |
| SQLite | 8 clients, different runs | 0.5.0 | 3,150 (3,036-3,226) | 12.5 ms | 743.2 ms (641.9-842.0) | 0 |
| SQLite | 8 clients, different runs | fix branch | 2,797 (2,728-2,934) | 12.6 ms | 938.0 ms (838.8-1,140.9) | 0 |
| SQLite | 8 clients, same run | 0.5.0 | 2,969 (2,866-3,136) | 12.9 ms | 738.4 ms (643.1-843.0) | 364 |
| SQLite | 8 clients, same run | fix branch | 2,788 (2,310-2,875) | 12.5 ms | 855.4 ms (748.4-942.4) | 0 |
| Postgres | 1 client | 0.5.0 | 2,445 (1,962-2,497) | 7.7 ms | 19.0 ms (12.3-22.7) | 0 |
| Postgres | 1 client | fix branch | 2,360 (1,866-2,435) | 8.1 ms | 17.4 ms (11.3-23.3) | 0 |
| Postgres | 8 clients, different runs | 0.5.0 | 2,440 (2,397-2,479) | 63.0 ms | 111.9 ms (104.4-116.4) | 0 |
| Postgres | 8 clients, different runs | fix branch | 2,307 (2,204-2,341) | 66.7 ms | 116.8 ms (114.1-130.4) | 0 |
| Postgres | 8 clients, same run | 0.5.0 | 2,413 (2,324-2,462) | 60.9 ms | 110.7 ms (105.2-117.7) | 600 |
| Postgres | 8 clients, same run | fix branch | 2,322 (2,267-2,435) | 65.2 ms | 118.1 ms (108.4-123.0) | 0 |

## Run 2: SQLite, with a variant that doesn't lock on SQLite

The variant (not on the branch) keeps 0.5.0's read-then-insert on SQLite and relies on the
rollback-and-redo of a batch that hits a unique-key error; Postgres as on the branch.

```
python scripts/bench_ingest_concurrency.py --repeats 5 --label "fix branch" \
  --compare 0.5.0=<worktree>/src --compare "variant: SQLite optimistic"=<copy>/src
```

| Backend | Phase | Version | spans/s (median, range) | p50 (median) | p99 (median, range) | Not 202 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SQLite | 1 client | 0.5.0 | 2,844 (2,795-2,909) | 6.6 ms | 12.5 ms (11.9-13.8) | 0 |
| SQLite | 1 client | variant: SQLite optimistic | 2,749 (2,685-2,809) | 6.8 ms | 13.8 ms (12.0-18.0) | 0 |
| SQLite | 1 client | fix branch | 2,722 (2,714-2,793) | 6.8 ms | 13.0 ms (12.0-16.5) | 0 |
| SQLite | 8 clients, different runs | 0.5.0 | 3,165 (3,060-3,297) | 12.8 ms | 738.8 ms (641.6-742.6) | 0 |
| SQLite | 8 clients, different runs | variant: SQLite optimistic | 3,107 (3,010-3,208) | 13.0 ms | 642.5 ms (640.0-740.0) | 0 |
| SQLite | 8 clients, different runs | fix branch | 2,905 (2,820-2,955) | 12.5 ms | 939.6 ms (845.7-940.9) | 0 |
| SQLite | 8 clients, same run | 0.5.0 | 3,048 (2,991-3,140) | 12.7 ms | 645.3 ms (640.4-936.8) | 370 |
| SQLite | 8 clients, same run | variant: SQLite optimistic | 3,064 (3,037-3,169) | 12.8 ms | 745.0 ms (644.5-791.7) | 0 |
| SQLite | 8 clients, same run | fix branch | 2,815 (2,705-2,894) | 12.7 ms | 939.3 ms (840.7-941.6) | 0 |

In both runs every run of the same-run phase had the stored event count of the batches
stored for it. SQLite p99 values cluster near 640, 740, 840 and 940 ms: the waits of
SQLite's busy handler for the write lock, which 8 writers contend for.
