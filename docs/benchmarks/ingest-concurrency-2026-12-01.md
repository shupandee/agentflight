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
- 0.5.0: `f25434e` (`v0.5.0`) from a `git worktree`

## Run 3: 0.5.1 (SQLite and Postgres)

0.5.1 locks the batch's runs before reading on Postgres; on SQLite it reads without the
write lock, as 0.5.0, and redoes a batch that loses a unique-key race.

```
python scripts/bench_ingest_concurrency.py --repeats 5 --label "0.5.1" \
  --compare 0.5.0=<worktree>/src --postgres <scratch database URL>
```

| Backend | Phase | Version | spans/s (median, range) | p50 (median) | p99 (median, range) | Not 202 |
| --- | --- | --- | ---: | ---: | ---: | ---: |
| SQLite | 1 client | 0.5.0 | 2,896 (2,797-2,951) | 6.4 ms | 12.7 ms (12.3-14.2) | 0 |
| SQLite | 1 client | 0.5.1 | 2,852 (2,740-2,917) | 6.5 ms | 13.0 ms (12.0-14.9) | 0 |
| SQLite | 8 clients, different runs | 0.5.0 | 3,201 (3,136-3,274) | 12.6 ms | 643.4 ms (641.2-747.5) | 0 |
| SQLite | 8 clients, different runs | 0.5.1 | 3,180 (3,110-3,219) | 12.5 ms | 741.8 ms (739.4-743.2) | 0 |
| SQLite | 8 clients, same run | 0.5.0 | 3,045 (2,947-3,281) | 12.5 ms | 736.5 ms (544.2-752.8) | 415 |
| SQLite | 8 clients, same run | 0.5.1 | 3,168 (3,113-3,213) | 12.3 ms | 671.2 ms (546.2-741.3) | 0 |
| Postgres | 1 client | 0.5.0 | 2,509 (2,441-2,611) | 7.4 ms | 13.0 ms (10.4-20.7) | 0 |
| Postgres | 1 client | 0.5.1 | 2,387 (2,323-2,424) | 7.8 ms | 17.9 ms (14.1-24.0) | 0 |
| Postgres | 8 clients, different runs | 0.5.0 | 2,518 (2,316-2,595) | 60.9 ms | 107.5 ms (100.1-118.4) | 0 |
| Postgres | 8 clients, different runs | 0.5.1 | 2,363 (2,246-2,401) | 64.8 ms | 110.6 ms (106.6-115.3) | 0 |
| Postgres | 8 clients, same run | 0.5.0 | 2,436 (2,155-2,547) | 60.0 ms | 106.5 ms (99.7-119.5) | 627 |
| Postgres | 8 clients, same run | 0.5.1 | 2,420 (2,388-2,449) | 63.3 ms | 107.9 ms (105.9-114.1) | 0 |

With 8 clients sending different runs, 0.5.1 stores 0.7% fewer spans/s than 0.5.0 on
SQLite (within the spread of the repeats) and 6% fewer on Postgres, where batches still
lock their runs; with one client 2% fewer on SQLite and 5% fewer on Postgres. The SQLite
p99 of the different-runs phase is one step of SQLite's busy handler higher (742 ms,
739-743, against 643 ms, 641-748; see below); the same-run phase is the other way round.

## Previous measurements (a design that wasn't released)

Runs 1 and 2 measured an earlier version of the fix ("fix branch", before the version
bump; its server reports 0.5.0) that took the write lock on SQLite before reading the
batch's runs. It cost 8-11% spans/s on SQLite with 8 clients, so 0.5.1 doesn't lock on
SQLite. They are kept for the comparison.

### Run 1: SQLite and Postgres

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

### Run 2: SQLite, with a variant that doesn't lock on SQLite

The variant is the design 0.5.1 uses on SQLite, measured before one more change: a run's
start lowered by non-root spans is now written as a SQL expression (run 3 includes it).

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

In all three runs every run of the same-run phase had the stored event count of the batches
stored for it. SQLite p99 values cluster near 640, 740, 840 and 940 ms: the waits of
SQLite's busy handler for the write lock, which 8 writers contend for.
