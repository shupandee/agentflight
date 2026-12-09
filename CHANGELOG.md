# Changelog

All notable changes to AgentFlight. The HTTP API is versioned by its `/v1` prefix (see
"HTTP API versioning" under 0.1.0); every change that can break a client is listed under
**Behaviour changes**.

## 0.5.2 (2026-12-09)

**Features**

- **`agentflight diff` takes exported bundle files.** `agentflight diff base.afb.jsonl
  head.afb.jsonl` diffs two runs from `agentflight-server export` files with no server or
  database, and prints the same output and exit codes as a server diff of the same runs
  (`--json`, `--no-payloads` and `--strict` work as before). A bundle is recognised by its
  name (`*.afb.jsonl`, `.gz`) or its content, is checked as `import` checks it (format,
  `schema_version`, `content_sha256`, `sha256`), and can be mixed with a stored run id.
  A bundle with several runs needs `bundle.afb.jsonl#RUN_ID`; the error lists the ids.
  No change to the bundle format or to the HTTP API. The README's "Diff two runs offline"
  shows it.

## 0.5.1 (2026-12-01)

A fix for concurrent ingest, and timestamps in the server log. No database migration, no
change to the bundle format or to `/v1` (one more case of an existing `503`).

**Fixes**

- **Concurrent first batches of a new run no longer fail with `500`** (in 0.4.x and 0.5.0).
  `POST /v1/spans` read the batch's runs and events, then inserted the missing ones, so two
  batches for a run that didn't exist yet both inserted it and the second failed with a
  unique-key error (`UNIQUE constraint failed: runs.id` on SQLite, `UniqueViolation` on
  Postgres): a `500`, and its spans were lost unless the client retried. The same happened
  to events when concurrent batches carried the same span (a re-sent run span) of a stored
  run. OTLP ingest (`POST /v1/traces`) had the same race and answered `503`, so OTLP
  exporters retried. Now:
  - **Postgres:** each batch creates its runs with insert-or-ignore and locks them
    (`SELECT ... FOR UPDATE`, in id order) before reading their events, so batches for
    the same run take turns.
  - **SQLite:** a batch reads as before, without the write lock; one that then loses the
    race to insert a run or span gets the unique-key error, is rolled back and redone.
    Totals (including cache tokens) are recomputed in SQL inside the write transaction,
    so they count every committed span. A run's start, lowered by spans other than the
    run span, is now written as a SQL expression against the stored value: before, a
    batch that had read the run before a concurrent batch stored its run span wrote back
    the start it had read (also in 0.4.x and 0.5.0).
  - A batch that collides (a unique key, or on Postgres a deadlock or serialization
    failure) is rolled back and re-run, up to 3 times; after that `503` with
    `Retry-After: 1`, never `500`, and nothing of it is stored. Cost, measured on one
  machine (`docs/benchmarks/ingest-concurrency-2026-12-01.md`, median of 5): with 8
  clients sending different runs, 0.7% fewer spans/s on SQLite (within the spread of the
  repeats) and 6% fewer on Postgres; with one client 2% fewer on SQLite and 5% fewer on
  Postgres.
- **An import that the database refuses now says it can be retried:** the reason of a
  `failed` run reads "... rolled back, nothing of this run was written, so it can be
  imported again: retry the import", plus "(a concurrent write may have stored the same
  run or span)" for a unique-key error.

**Documentation**

- What the SDK does with a `503`: with a spool the spans are spooled and re-sent; without
  one the batch is dropped (not kept in memory, not re-sent) and one warning is logged per
  export; those spans aren't counted in `dropped_spans()`. The README said the SDK keeps
  the spans to retry, which is true only with a spool.

**Behaviour changes**

- **`agentflight-server serve` log lines start with the local time** (ISO 8601 with
  milliseconds and UTC offset) on access, uvicorn and AgentFlight lines. A log parser that
  expects lines to start with the level (`INFO:`) needs to skip the time, or set
  `AGENTFLIGHT_LOG_TIMESTAMPS=false` for the formats of 0.5.0. Other `agentflight-server`
  commands (`migrate`, `cleanup`, `export`, `import`) are unchanged.

## 0.5.0 (2026-12-01)

The Agents view, and cached-input token counts. **Database migration `0006`** (run
`agentflight-server migrate`; the Compose setup applies it on start). No change to the
bundle format (`schema_version: 1`; bundles from 0.4.x import unchanged). `/v1` gains one endpoint and optional fields only.

### Added

- **Agents tab** (`/ui/runs/{id}/agents`) and **`GET /v1/runs/{id}/agents`** (read
  permission): one box per agent with its task, model, status, duration, tokens (new
  input vs. cache read / cache write), LLM and tool calls, distinct failures and
  sub-agent count rolled up over its subtree (inclusive), plus its **own** totals (its
  spans without its sub-agents' subtrees) and its own and inclusive share of the run's
  tokens (`own`, `own_share`, `share` in the API); a summary line (who failed, who used
  the most **own** tokens, running groups, linked runs); sort by start, own tokens or
  errors; "show all nodes" (`all_nodes=true`). Connector lines and bars are CSS and SVG
  only: no JavaScript, no inline style, the Content-Security-Policy is unchanged.
  - The tab is on every run page. A run with no agents (every run recorded before
    0.5.0, including node spans without `agentflight.agent.name`) says "No agents
    recorded in this run", keeps the `main` box with the run's totals, and links "show
    all nodes" when the run has node spans.
  - An agent is a `node` span with **`agentflight.agent.name`** (required marker), and
    optional `agentflight.agent.task`, `agentflight.agent.model`,
    `agentflight.agent.launch_span_id`; prompt and final output are
    `agentflight.node.input` / `agentflight.node.output`. A node whose name was removed by
    server-side redaction (listed in `agentflight.redacted`) stays an agent.
  - Parent agent: the nearest agent ancestor in the span tree, else the nearest agent at
    or above the span named by `launch_span_id`, else the run (`main`). A dangling,
    self-referencing or looping `launch_span_id` is ignored.
  - Spans whose parent span hasn't been received are grouped by the missing parent as a
    "running" box under `main`; they are never left out of the totals. `main` equals the
    run's stored totals.
  - Linked sub-agent runs are separate boxes under the agent whose span started them,
    with their own totals (not added to the parent run's).
  - Runs over **`AGENTFLIGHT_MAX_AGENT_VIEW_SPANS`** spans (default `50000`) get `413`
    from the API and a plain explanation on the page.
- **Agent drill-down:** `/ui/runs/{id}?span=<span_id>` shows the timeline of one span's
  subtree (paged, "load more" keeps the filter) with the agent's name, task, model,
  error, prompt and final output (marked when redacted or truncated) at the top, in a
  card with the same status colouring as the agent's box (red border for a failed
  agent).
- **`agentflight.agent(name, *, task, model, launch_span_id, input)`** (SDK): a context
  manager recording an agent span; `handle.input` / `handle.output` set the prompt and
  report through the `redact` hook and `max_attr_chars`.
- **LangGraph `agent_nodes`:** `AgentFlightCallbackHandler(agent_nodes=...)` (names or a
  `(name, metadata) -> bool` function) marks nodes as agents, with task and model from the
  node's metadata, else the model of its first model call. The default marks none.
- **Cached input tokens:** `agentflight.llm.cache_read_tokens` /
  `agentflight.llm.cache_write_tokens`, sub-counts of `agentflight.llm.tokens_in`, which
  is defined as the **total input including cached tokens**. Stored in new
  `tokens_cache_read` / `tokens_cache_write` columns on events and runs (summed; `null`
  when not reported), returned in run summaries, shown on the run page ("Input
  breakdown") and the Agents tab ("new input" = total - read - write, clamped at 0 and
  flagged if the sub-counts exceed the total). Only non-negative integers are accepted
  (never coerced to 0). Both keys are protected from server-side redaction, like the
  other token counts.
  - `LLMCall.record(..., cache_read_tokens=, cache_write_tokens=,
    input_includes_cache=True, usage=None)` and `agentflight.normalize_usage(usage)`
    normalize Anthropic (input excludes cache: summed), OpenAI Chat Completions and
    Responses (input includes cache: kept, `cached_tokens` is the read count) and
    LangChain `usage_metadata`.
  - The OpenAI integration records `prompt_tokens_details.cached_tokens`; the LangGraph
    handler records `input_token_details.cache_read` / `cache_creation`.
- `scripts/bench_agents.py` and `scripts/bench_migration_0006.py`, with one-machine
  results in `docs/benchmarks/`. `scripts/smoke_release.py` checks the agents view
  (a sub-agent with own vs inclusive totals, a failed agent, an orphan group, cache
  sub-counts within `tokens_in`, the `413` cap) for 0.5.0 and later.

### Migration `0006`

Adds nullable `tokens_cache_read` / `tokens_cache_write` (BIGINT) to `events` and `runs`
and backfills them from stored attributes: 5,000 events per UPDATE, one transaction per
batch, in primary-key order, then run totals 500 runs per UPDATE. Values that aren't
non-negative integers are left `null`. One machine, 1,000,000 events (1.66 GB): **11.0 s
on SQLite** (write lock held at most 121 ms at a time, median 48 ms; a concurrent writer
interleaved with no errors, worst wait 745 ms) and **30.5 s on Postgres 17** (row locks
only; concurrent reads and writes not blocked) ([measurements](docs/benchmarks/migration-0006-backfill-2026-11-30.md)).
**Downgrading 0006 on SQLite rebuilds both tables** (`events` and `runs`; about 29 s per
1,000,000 events on the same machine: 28.8 s measured); on Postgres it drops the columns
instantly (0.02 s). Import recomputes the columns from the attributes, so
bundles need no change.

### Behaviour changes

- `tokens_in` is documented as total input including cached tokens. Clients that
  recorded Anthropic's `input_tokens` (which excludes cache) as `tokens_in` undercounted;
  pass `usage=` or `input_includes_cache=False` to record the total.
- Span names (`agent:<name>`) are structural and never redacted, like other span names.

### Not in 0.5.0

- **OTLP `gen_ai.usage.*` cache counts are not mapped** (for example
  `gen_ai.usage.cache_read_input_tokens`): they are kept as attributes, and the cached
  fields (`tokens_cache_read` / `tokens_cache_write`, "new input") stay `null` for OTLP
  sources. OTLP input tokens are stored **as reported** in `gen_ai.usage.input_tokens`
  (or `prompt_tokens`), not normalized to include cache: an instrumentation that reports
  input without cached tokens gives `tokens_in` without them. Spans with
  `agentflight.llm.*` attributes sent over OTLP are read as on `/v1/spans`.
- An agents summary in `/ui/diff` (0.5.1).

## 0.4.1 (2026-11-30)

A patch release from dogfooding 0.4.0 with a client and the server on one Windows laptop.
No database migration (still revision `0005`), no change to the bundle format
(`schema_version: 1`) or to the `/v1` API.

**Nothing changes for existing setups that only use `AGENTFLIGHT_API_KEY`, apart from a
deprecation warning at server startup.** The key keeps every permission, viewer sessions
stay valid, and the SDK and `agentflight diff` keep reading `AGENTFLIGHT_API_KEY` as
before. `docker compose` passes the host's `AGENTFLIGHT_API_KEY` through as before (so the
warning shows in the server log), and `AGENTFLIGHT_ADMIN_API_KEY` next to it.

### Added

- **`AGENTFLIGHT_ADMIN_API_KEY`: the server's all-permission key.** `AGENTFLIGHT_API_KEY`
  is also what SDK clients send, so a server on the same machine inherited the
  recorder's key as its all-permission key: an ingest key also listed in
  `AGENTFLIGHT_API_KEYS` stopped the server ("AGENTFLIGHT_API_KEYS repeats
  AGENTFLIGHT_API_KEY"), and one not listed there silently got every permission. Now:
  - `AGENTFLIGHT_ADMIN_API_KEY` set: it is the all-permission key and the server **ignores
    `AGENTFLIGHT_API_KEY` completely**: no permissions (unless `AGENTFLIGHT_API_KEYS`
    lists it, then exactly those), no length check, not part of the duplicate-key check.
    One `INFO` line at startup: "AGENTFLIGHT_API_KEY is ignored by the server because
    AGENTFLIGHT_ADMIN_API_KEY is set (...)". Both being set is never an error.
  - Only `AGENTFLIGHT_API_KEY` set: still the all-permission key, with a deprecation
    `WARNING` at startup pointing to `AGENTFLIGHT_ADMIN_API_KEY`.
  - Moving the same key value from `AGENTFLIGHT_API_KEY` to `AGENTFLIGHT_ADMIN_API_KEY`
    keeps viewer sessions valid: the default session secret is derived from the key
    values, not the variable names (tested).
  - The ignored key is still scrubbed from the server's logs.
  - README: the precedence table and "Client and server on one machine".
- **`AGENTFLIGHT_PARENT_RUN` (SDK):** a run started with no `parent_run_id` argument and
  outside any other run in the process links to the run id in this environment variable,
  for agent frameworks and hooks that spawn processes without passing an id. The link is
  stored with `parent_source: "explicit"` (as with `parent_run_id=`) and no
  `parent_span_id`. The value must match `\A[0-9a-f]{32}\Z` (an invalid one is ignored
  with a warning that doesn't echo it; an empty one means unset), an explicit
  `parent_run_id` and an enclosing run both win over it, and a run is never linked to
  itself (for the argument too: the link is dropped with a warning). The variable is
  inherited by every descendant process, so grandchildren link to the same parent unless
  the launcher in between overrides or clears it (README, "Sub-agent runs").
- **Run at login:** `docs/run-at-login.md` has recipes for Windows Task Scheduler (no
  72-hour limit), a Linux `systemd --user` unit and a macOS `launchd` agent, so the server
  doesn't stop with the terminal that started it.
- **Release dry run:** `release.yml` can be started by hand (`workflow_dispatch`, with an
  optional expected `version`). It runs CI, the build, `scripts/smoke_release.py` and the
  artifact hand-off, verifies the downloaded files' SHA-256 sums like the publish job, and
  stops before the PyPI upload. The publish job runs only for a pushed `v*` tag, so a dry
  run needs no `pypi` approval and never uploads.

### Changed

- The startup error for an all-permission key repeated in `AGENTFLIGHT_API_KEYS` names the
  variable it came from. For `AGENTFLIGHT_API_KEY` it explains the client/server overlap
  and says to set `AGENTFLIGHT_ADMIN_API_KEY`; the missing-key error names
  `AGENTFLIGHT_ADMIN_API_KEY` first.
- The SDK sets a run's parent attributes (`agentflight.run.parent_run_id`,
  `parent_span_id`) right after the run span starts instead of in its start attributes,
  so it can check them against the run's own id. The exported span is the same.
- `docker-compose.yml` passes both `AGENTFLIGHT_ADMIN_API_KEY` and `AGENTFLIGHT_API_KEY`
  from the host (each empty if unset), so the server applies the precedence above. It no
  longer stops at `docker compose up` when `AGENTFLIGHT_API_KEY` is unset; with neither
  key, the server refuses to start and says why. If the host's `AGENTFLIGHT_API_KEY` is a
  scoped or ingest-only client key, set `AGENTFLIGHT_ADMIN_API_KEY`, or that key becomes
  the all-permission key inside the container.
- `scripts/smoke_release.py` runs the server (0.4.1 and later) with the single-machine
  setup: the admin key in `AGENTFLIGHT_ADMIN_API_KEY` and a client's ingest key in the
  inherited `AGENTFLIGHT_API_KEY`, also listed in `AGENTFLIGHT_API_KEYS`; it checks that
  key stays ingest-only and that the server logged it was ignored.
- CI and release actions moved to their Node.js 24 majors: `actions/checkout@v7`,
  `actions/setup-python@v7`, `actions/upload-artifact@v7` and `actions/download-artifact@v8`
  (the upload/download pair released together, changed together).

### Documentation

- **Raw HTTP clients have no spool:** a hook posting to `/v1/spans` without the SDK loses
  what it sends while the server is down; README (HTTP API, Failure isolation) says so and
  points to the SDK's `spool_dir` (resending is safe; spans are upserted by span id).
- README: a "Sub-agent runs" section (the viewer and OTLP sections already linked to it).

### Deferred to 0.5.0

- Separate cached-read and cache-write token counts, so `tokens_in` isn't read as new
  input or cost. It needs a migration and a bundle `schema_version`, so it isn't in a patch
  release; until then a recorder can put them in span attributes of its own.

## 0.4.0 (2026-11-29)

**License: AgentFlight 0.4.0 is the first release published under the Apache License,
Version 2.0 (SPDX `Apache-2.0`).** Releases up to and including 0.3.0 were published
under MIT and stay available under MIT. The relicensing commit landed on `main` after
0.3.0 (PR #21), so it applies from 0.4.0 onward. `LICENSE` holds the full Apache 2.0 text,
and the package metadata declares `license = "Apache-2.0"`.

**Bundle format: `schema_version: 1` is stable from 0.4.0.** Bundles written by
0.4.0 will be read by every later 0.x release. From now on, any change to the bundle's
fields, line types or `content_sha256` rules comes with a new `schema_version`, and newer
releases keep reading version 1. The reader refuses unknown keys, so even an additive
change needs a new version. Two real v1 bundles written by 0.4.0 are committed as test
fixtures, `tests/fixtures/bundle-v1.jsonl` (plain) and `tests/fixtures/bundle-v1.jsonl.gz`
(gzipped), and `tests/test_bundle_v1_fixture.py` asserts that both import with the same
pinned `content_sha256` values on SQLite and on Postgres. (Earlier development builds
called the format "unstable until 0.4.0". No released version wrote bundles before this
one.)

**Compatibility (checked with 0.3.0 from PyPI and the 0.4.0 wheel, on SQLite and Postgres
17):** the 0.3.0 SDK records into a 0.4.0 server with no warnings (runs, sub-agent links and
statuses as recorded; the runs can be diffed, exported and imported). The 0.4.0 SDK records
into a 0.3.0 server with no warnings; `agentflight diff` against a 0.3.0 server exits 2 with
"probably older than this client", and `agentflight diff --local` works. A 0.3.0 database
needs no migration (revision 0005): a 0.4.0 server starts on it, every field 0.3.0 returned
for its runs is unchanged, and they can be diffed, exported and imported; a SQLite file is
switched to WAL on first start. The SDK fix for spans that can't be encoded as JSON (see
Fixed) is in the 0.4.0 SDK: a 0.3.0 SDK still loses and spools the whole batch, against
either server.

### Upgrade notes (read before upgrading)

- **SQLite database files now default to WAL mode** (`PRAGMA journal_mode=WAL`, set on
  every connection; `AGENTFLIGHT_SQLITE_JOURNAL_MODE`, default `wal`, or `delete`,
  `truncate`, `persist`). With the rollback journal, a long read (such as an export's
  per-run read transaction) made every write wait, and writes failed after the 5 s busy
  timeout. On one machine, exporting a 100,000-span run read for 7.4 s and two ingest
  requests failed; in WAL mode none did (`docs/benchmarks/export-ingest-2026-11-29.md`).
  Three warnings:
  1. **Backups:** a file-copy backup must include the `-wal` file, or checkpoint first
     (`PRAGMA wal_checkpoint(TRUNCATE)`). `sqlite3 … ".backup"` is safe while the server
     runs.
  2. **Network filesystems (NFS, SMB) are unsupported** in WAL mode. Use a local disk or
     Postgres.
  3. **Existing databases are converted on first start.** The first connection switches
     the file to WAL and it stays that way. `-wal` and `-shm` files appear beside it. To
     keep the old journal, set `AGENTFLIGHT_SQLITE_JOURNAL_MODE=delete`.
  In-memory databases are unchanged.
- **New `import` permission (`Permission.IMPORT`).** `POST /v1/import` needs it; `ingest`
  isn't enough, so a leaked recorder key can't import. `on_conflict=replace` also needs
  `delete`. The all-permission `AGENTFLIGHT_API_KEY` has it. Scoped keys need it added
  explicitly, e.g. `AGENTFLIGHT_API_KEYS="key:import"` or `key:import+read`.
- **`503` with `Retry-After` on a locked database.** A write that waits out SQLite's busy
  timeout (behind another write, such as an import) now gets `503` with `Retry-After`
  instead of `500`, on ingest and every other endpoint. The SDK keeps the spans and
  retries (or spools them), and OTLP exporters retry.
- **Ingest refuses spans holding values it can't store or read back, one span at a
  time:** a lone UTF-16 surrogate in an attribute or span event attribute key or value, or
  a structured attribute value nested more than 100 levels. Before, the first was a `500`
  for the whole request (nothing stored) and the second was stored and later broke reads
  and export.
  - **`POST /v1/spans`:** only the bad span is refused. The rest of the batch is stored
    and the answer is `202` with the bad spans counted in `rejected` and named in
    `error_message` (`span <index> (<span_id>): attribute '<key>' ...`, never a value), as
    for spans whose server-side redaction fails. A whole request is still refused when
    it doesn't match the schema (`422`, e.g. a malformed id or a name over 255
    characters) or breaks a size limit (`413`).
  - **`POST /v1/traces` (OTLP):** a too-deep span is counted in `partial_success` and
    the rest stored. A lone surrogate can't reach the server (protobuf strings are UTF-8;
    an OTLP JSON body holding one is a `400`).
  - **SDK:** a `202` with `rejected` spans is logged in one warning ("the server rejected
    N spans (not stored, not retried)"); those spans are neither retried nor spooled. A
    `422` for a whole request drops that batch (one warning, `HTTP 422`); it is sent once,
    never retried or spooled, and a spooled batch answered `422` on replay is deleted from
    the spool. Like any non-retryable failure, it ends that export: halves of a split
    batch not yet sent are kept for the next export (spooled, with a spool).
- Ingest strips client-sent `agentflight.import.*` attributes, which only the importer
  writes. `POST /v1/spans` responses gain `stripped_attributes` with the count
  (additive).
- SQLite now stores JSON columns with non-ASCII characters as they are, not as `\uXXXX`
  escapes. Existing rows are unchanged.
- No database migration: the schema is still at revision 0005.

### Added: run diff

- **Core:** `agentflight.diff_runs(base, head)` returns a `RunDiff`.
  - **What it compares:** two run documents (`GET /v1/runs/{id}` responses or
    `Recording.run`). It reports matched spans, what changed in each pair (with JSON paths
    and capped text diffs), added and removed spans, and run-level deltas. Timing and
    usage are reported but never count as a difference on their own.
  - **Matching:** a replay or fork is paired with its source by step index. Other runs
    are matched through the span tree.
  - **Redacted values:** they are never reported as equal; they come out `unknown`.
  - **Limits:** set in `DiffOptions` and checked before any work (`DiffTooLarge`). The
    defaults come from a one-machine benchmark (`docs/benchmarks/diff-caps-2026-11-29.md`).
  - `Recording.diff(other)` is a shortcut for the same comparison.
- **API:** `GET /v1/runs/{base_id}/diff/{head_id}` (read permission;
  `payload_diffs=false` skips text diffs).
  - `404` for an unknown or malformed id.
  - `413` over `AGENTFLIGHT_MAX_DIFF_SPANS` (10,000) or `AGENTFLIGHT_MAX_DIFF_CHARS` (32 Mi
    characters of stored JSON), checked before payloads load.
  - `429` with `Retry-After: 2` when `AGENTFLIGHT_MAX_CONCURRENT_DIFFS` (2 per process)
    diffs are running.
  - Diffs run in **worker processes**, one per slot, so they don't stall span ingest
    (`AGENTFLIGHT_DIFF_PROCESSES=false` for a thread). A dead worker is a `503`.
- **Viewer:** `/ui/diff?base=…&head=…` shows matched spans as a tree with what changed,
  plus a lazily loaded panel per span pair.
  - Redacted or truncated values show as "not comparable".
  - Replays and forks link to "Compare with source run".
  - The run list gains "Use as base" and "Compare as head".
- **CLI:** `agentflight diff BASE HEAD` compares two run ids on a server, or two saved
  runs offline.
  - Exit codes: 0 same, 1 different, 3 not comparable (1 with `--strict`), 2 on errors.
  - Options: `--json`, `--no-payloads`, `--retries` (retries `429` honouring
    `Retry-After`), and `--local`.

### Added: export and import

- **Export:** `agentflight-server export` (on the database), `GET /v1/runs/{id}/export`
  and `GET /v1/export` (read permission) write runs to a versioned JSONL bundle.
  - **Format:** `schema_version: 1`, optionally gzipped. Each run has a `content_sha256`
    that is the same on SQLite and Postgres, and the file ends with an end record holding
    counts and a sha256.
  - **Consistency:** each run is read in its own read transaction and spooled (8 MiB in
    memory, then an owner-only unnamed temporary file capped by
    `AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES`, 1 GiB).
  - **Caps:** `--max-runs` 1,000 on the CLI; `AGENTFLIGHT_MAX_EXPORT_RUNS` 500 on the API,
    `413` before streaming.
  - **Options:** linked runs with `--with-children` / `--with-replay-source`; export-time
    redaction with `--redaction-file` / `apply_policy=true`.
  - The reader is `agentflight.bundle`.
- **Import:** `agentflight-server import FILE|-` and `POST /v1/import` (the `import`
  permission).
  - **Validate first:** the whole bundle is checked before anything is written: size caps
    (`AGENTFLIGHT_MAX_IMPORT_BYTES` 128 MiB and `AGENTFLIGHT_MAX_IMPORT_RUNS` 500 over
    HTTP; `--max-bytes` 4 GiB and `--max-runs` 1,000 on the CLI), format, hashes, and the
    target's ingest limits. A bad bundle is refused with nothing written (`400`/`413`, CLI
    exit 2).
  - **Write:** one transaction per run (`--atomic` for the whole bundle), committed after
    the stored copy is read back and its hash matches. Run fields and totals are
    recomputed from the events; differences from the run line are reported as
    `adjustments`. The server's redaction policy applies as at ingest, and the hash is
    taken after it, so a second import is `unchanged`.
  - **Conflicts:** `on_conflict=skip-identical` (default), `replace` (needs `delete`),
    `remap` or `fail`.
    - `remap` gives every run of the bundle a deterministic new id from its id and
      content, so the same run is one copy from any bundle.
    - With `remap`, a parent or replay-source link to a run outside the bundle is cleared,
      and the original id is kept in `agentflight.import.original_parent_run_id` /
      `original_replay_source_run` (well-formed run ids only).
    - Over HTTP, conflict and span-clash reasons describe the stored run only to a key
      that also has `read`; an import-only key gets "stored with different content". This
      applies to dry runs too.
  - **Span ids:** a span id already stored under another run refuses the run, unless that
    run is a copy of the same run holding the same span (same parent, kind, name and start
    time). The check runs inside the write transaction (Postgres imports take an advisory
    lock).
  - **Provenance:** `agentflight.import.bundle_id`, `imported_at_ns` and
    `original_run_id` (when remapped), plus the two `original_*` link keys when set. These
    are protected from redaction and left out of `content_sha256`.
  - **One import at a time** per server process: `429` with `Retry-After` for a second
    one. The body is spooled to an owner-only unnamed file first (writes off the event
    loop), and the lock is taken after, so a slow upload can't block other imports.
  - `--dry-run` / `dry_run=true` reports without writing. CLI exit 1 / HTTP `409` when
    some run isn't stored.
- **Reader and ingest hardening:**
  - **Reader:** malformed bundles are refused with `400` "import refused, nothing
    written" instead of crashing: lone surrogates, lines nested more than 128 levels
    (checked by a linear scan before parsing), and lines like 200,000 `[`.
  - **Read paths:** a stored string whose JSON would decode to a lone surrogate, or nest
    more than 100 levels, is returned as the stored string instead of a `500`.
  - Postgres refuses NUL characters in an imported run, naming the span.
- Design notes: `docs/design/run-diff-export.md`. Benchmarks are in
  `docs/benchmarks/` (each one machine).

### Changed

- The viewer's security headers come from a plain ASGI middleware. An aborted streamed
  export now reaches the client as an incomplete transfer.
- The replay step definition moved to `agentflight.steps`. `agentflight.replayer.Step`
  and `STEP_KINDS` still import from the old place.
- `agentflight.redaction.merge_reports()` merges two `agentflight.redacted` maps.
- **Release workflow:** before anything is uploaded, `scripts/smoke_release.py` checks the
  built sdist and wheel (`twine check --strict`, the Apache-2.0 `LICENSE` and
  `License-Expression` in both) and runs an end-to-end test of the wheel in a fresh venv
  (ingest, diff, export, import, viewer headers). The upload job publishes those exact
  files (sha256 checked) and waits for a required reviewer on the `pypi` environment. The
  same script runs against a PyPI install with `--pypi VERSION`.

### Fixed

- **Unhandled errors under `/ui` were sent without the viewer's security headers**
  (`Content-Security-Policy`, `X-Content-Type-Options`, `X-Frame-Options`,
  `Referrer-Policy`): Starlette's outermost error handler sent the `500` outside the
  header middleware. The middleware now sends that `500` itself, with the headers.
- **Run and span ids were matched with `re.match` and `$`,** which also matches before a
  trailing newline: an `agentflight.run.parent_run_id` ending in `\n` was stored as the
  run's parent and the exported bundle was then refused. Ids are now matched whole in
  ingest, the viewer and the SDK's parent context.
- **SDK: a span that can't be encoded as JSON blocked its whole batch.** A lone UTF-16
  surrogate (for example in an exception message) or NaN/Infinity in an attribute made
  encoding the request fail before sending (httpx 0.28 and later encode the body as UTF-8
  JSON without NaN); the whole batch was treated as a transport
  error, retried and spooled, and failed the same way on every replay until the spool
  file aged out (and the warning included the request body). Now only that span is
  dropped (one warning without values, not retried, not spooled) and the rest of the
  batch is sent; an already spooled batch is sent without it.
- **Changelog wording (OTLP and lone surrogates):** an earlier entry for this release
  said a lone surrogate sent over OTLP rejects only that span. OTLP can't carry one: the
  protobuf body holds UTF-8 strings, and an OTLP JSON body with one is refused with `400`
  (nothing stored).

## 0.3.0 (2026-11-28)

Sub-agent runs, server-side redaction, and spool fixes. Upgrade the server with
`agentflight-server migrate` (migration `0005`). The 0.2.0 SDK records into a 0.3.0 server
and the 0.3.0 SDK into a 0.2.0 server.

### Added

- **Sub-agent runs (`parent_run_id`):** a run started inside another AgentFlight run is
  linked to it. The child is still its own run and trace; its run span carries
  `agentflight.run.parent_run_id` and `agentflight.run.parent_span_id` (the span that was
  open in the parent when the child started). `agentflight.run()` also takes
  `parent_run_id=` (a run id or `RunHandle`) and `parent_span_id=` to link a run started
  where the context doesn't carry over (another process, a thread without it). A malformed
  id is ignored with a warning; recording never raises.
- The server stores the link (`runs.parent_run_id`, `runs.parent_span_id`, and an index on
  the first), reads it from `/v1/spans` and from OTLP: an `agentflight.run.parent_run_id`
  attribute on a root span, or else a root span whose span links all point into exactly one
  other trace (`AGENTFLIGHT_OTLP_INFER_PARENT_FROM_LINKS=false` turns link inference off;
  an explicit parent always wins). The link's source is stored (`runs.parent_source`:
  `explicit` or `inferred`). Run responses gain `parent_run_id`, `parent_span_id` and
  `parent_source`; a single run also `child_run_count`. `GET /v1/runs` gains `parent_run_id=` (the runs a run started) and
  `has_parent=true|false` (only sub-agent runs, or only top-level runs).
- The viewer links a sub-agent run to its parent ("sub-agent run of X", or "started from
  run X" for inferred links; "parent not recorded" when the parent isn't stored), lists a
  run's sub-agent runs on its page and marks the span each one started from, and filters by
  parent run with a toggle that hides sub-agent runs (`has_parent=false`).
- README: an Install section with every `agentflight-sdk` install form and the import
  name (`agentflight`).
- **Server-side redaction (opt-in):** `AGENTFLIGHT_REDACTION_FILE` points the server at a
  TOML policy (rules with `keys`, `patterns`, `attributes` or a `preset`: `bearer`,
  `aws-access-key-id`, `openai-key`; `action` `mask` or `drop`; `scope`) that is applied
  to every span from `POST /v1/spans` and `POST /v1/traces` before it is stored or
  anything is derived from it. Key rules also apply to JSON carried in plain string
  attributes (OTLP `gen_ai.*`), and truncated or unparsable payloads are matched as text.
  Structural attributes (kind, tool and model names, ids, counts, `agentflight.replay.*`)
  are never redacted. An invalid policy stops the server from starting.
- Redaction skips parsing a JSON payload when nothing in the policy can match it (no
  backslash escapes, no key rule name in the text, no pattern match, only ASCII key rule
  names, and no anchored or lookaround pattern in the policy); the result is the same as
  the full walk. Multi-line payloads (escaped newlines) still take the full walk.
- Redaction runs a preset's pattern only when the text contains one of the literals every
  match of it contains (`bearer`, case-insensitive; `AKIA` or `ASIA`; `sk-`), and a text
  key rule's pattern only when the key appears in the lowercased text. Same matches and
  markers; with a two-rule policy a 512-span ingest took about half the time.
- The server records what it redacted in `agentflight.redacted`, returned as each event's
  `redacted` field. `AGENTFLIGHT_REDACTION_ON_ERROR` (`redact`, the default, stores
  `[REDACTION_FAILED]`; `reject` drops the span) decides what happens when redaction fails.
- Replay: `RedactedInputError` (a `ReplayDivergence`) for a step whose recorded input was
  redacted by the server, raised even with `on_divergence="live"`; the separate opt-in
  `on_redacted_input="live"` on `replay()` and `fork()` runs live from there and is
  recorded on the run as `agentflight.replay.on_redacted_input`. A redacted recorded output
  raises `ReplayError` (supply it with `fork(..., output=...)`).
- **`POST /v1/spans` responses gain two fields (additive):** `rejected` (integer, spans not
  stored) and `error_message` (string, or `null` when `rejected` is `0`), as in OTLP
  `partial_success`. Both are always present. `accepted` now counts the spans stored; it
  equals the number sent unless redaction runs in `reject` mode and rejects some.
- The SDK exporter logs one warning per export when the server reports rejected spans, and
  neither retries nor spools them.

### Changed

- **Spool kill switch:** `configure(spool_enabled=False)` or `AGENTFLIGHT_SPOOL_ENABLED=false`
  turns the on-disk spool off even when a directory is configured, and logs one warning at
  startup when it overrides a directory.
- **A spool size or age of zero or less disables the spool.** `spool_max_bytes` and
  `spool_max_age_s`, or `AGENTFLIGHT_SPOOL_MAX_BYTES` and `AGENTFLIGHT_SPOOL_MAX_AGE_SECONDS`,
  now behave the same in code and in the environment: zero or negative turns the spool off
  with one warning and recording continues. Before, a non-positive size in the environment
  meant the 64 MiB default (with a warning), and one in code made `configure()` fail and disable
  recording altogether. A value that isn't a number is still ignored with a warning.
- **Sharing a spool directory between processes is safe.** (No locking; documented as
  "sharing works but may resend duplicates; one folder per process avoids that".) Cap
  eviction could delete a file another process was in the middle of sending, which lost
  those spans if the send then failed; senders now mark the file they are sending, and
  eviction and expiry skip marked files. If only files being sent are left, a new batch
  that doesn't fit is dropped and counted instead of going past the size cap.
- `422` responses no longer echo the submitted input (FastAPI's default included the
  offending values, which can be recorded payloads); they list `loc`, `msg` and `type`.
- Database errors are logged without their SQL parameters (`hide_parameters`).
- README: the spool holds recorded payloads as plain JSON on disk (owner-only `0700`/`0600`
  where the OS supports it) and the settings table.

### Behaviour changes

- **Runs can have a parent run (sub-agent runs).** A run started inside another run is
  linked to it as a sub-agent run, and `agentflight.run(parent_run_id=...)` links one
  explicitly. Nothing changes for runs that have no parent.
- **OTLP parents are inferred from span links by default.** A root span whose links all
  point into exactly one other trace is stored as started from that trace's run
  (`parent_source` `inferred`); an explicit `agentflight.run.parent_run_id` attribute
  always wins. To turn the inference off, set `AGENTFLIGHT_OTLP_INFER_PARENT_FROM_LINKS=false`
  on the server (links are still kept on the event as `otel.links`).
- **Database migration `0005`** adds three nullable columns (`parent_run_id`,
  `parent_span_id`, `parent_source`) and an index to `runs`. Run `agentflight-server
  migrate` when upgrading the server (existing runs have no parent).
- **Re-create the database if you ran unreleased `main` between the two `0005` commits.**
  `0005` first added only `parent_run_id` and `parent_span_id` (commit `842002b`) and gained
  `parent_source` in the next commit (`cd19d0c`), so a database migrated with the first
  version is already at `0005` without that column, and `migrate` won't add it. Those two
  commits reached `main` together (in the merge of PR #9), so this only affects a
  checkout of the branch or of `842002b` itself. Databases from 0.2.0 or earlier, or
  migrated with `cd19d0c` or later, are fine.
- **Migration `0005` is frozen from this release (v0.3.0).** A released migration is never
  edited: any further schema change goes in `0006` or later.
- `agentflight.run()` called inside another run now records a parent link on the nested run
  where it recorded none before. Nothing else about nested runs changes.
- **A spool size or age of zero or less disables the spool** (`spool_max_bytes`,
  `spool_max_age_s`, `AGENTFLIGHT_SPOOL_MAX_BYTES`, `AGENTFLIGHT_SPOOL_MAX_AGE_SECONDS`), with
  one warning; recording continues. Before, a non-positive size in the environment meant the
  64 MiB default, and one passed to `configure()` disabled recording altogether.
- **`POST /v1/spans` responses have two new fields,** `rejected` and `error_message`
  (always present; `error_message` is `null` when `rejected` is `0`), and `accepted` counts
  the spans stored. Clients that read the response strictly must allow the new fields.
- **Replay refuses redacted recordings.** A step whose recorded input was redacted by the
  server raises `RedactedInputError` (a `ReplayDivergence`), even with
  `on_divergence="live"`; only `on_redacted_input="live"` runs it live, and that is recorded
  on the run. A step whose recorded output was redacted raises `ReplayError` (pass the output
  with `fork(..., output=...)`). Runs recorded without a server policy are unaffected.
- **Server-side redaction is off by default and not retroactive.** Nothing is redacted
  unless `AGENTFLIGHT_REDACTION_FILE` is set. A policy applies only to spans received after
  the server (re)starts with it; spans already stored, backups and replicas are not
  rewritten.

### Security

- **Viewer session cookies with non-ASCII characters no longer cause a `500`.** A crafted
  `agentflight_session` cookie made `/ui` raise an error in the signature check
  (`hmac.compare_digest` on `str`); it is now treated as no session and redirects to sign-in.
  The signature is still compared in constant time over its full length
  (`hmac.compare_digest`, now on bytes). No session could be forged either way.

## 0.2.0 (2026-11-28)

### Added

- **OTLP ingest:** `POST /v1/traces` accepts OTLP/HTTP trace exports
  (`application/x-protobuf` or `application/json`, optionally `Content-Encoding: gzip`), so
  any OpenTelemetry-instrumented agent or Collector can record runs without the SDK. Same
  `ingest` key auth and ingest limits as `POST /v1/spans`; the 16 MiB body cap applies to the
  decompressed body too. Responses follow the OTLP spec: `partial_success` for spans that
  can't be stored, `google.rpc.Status` errors with `400`/`401`/`403`/`413`/`415`, and a
  retryable `503` only when the database is unavailable. Spans with a name or span event
  name over 255 characters are rejected that way, as on `/v1/spans`.
- OTLP spans map onto runs: the trace is the run and its parentless span closes it;
  `gen_ai.*` operations, models, tokens and tool names become `llm` and `tool` events that
  count in run totals and filters; `service.*` and `deployment.environment` become run
  metadata; every other attribute (resource attributes as `otel.resource.*`) is kept.
  Spans with `agentflight.*` attributes are read as on `/v1/spans`. Re-sent batches are
  idempotent. See "OTLP ingest" in the README for limitations (no replay or cost for
  OTLP-only runs).
- The server depends on `opentelemetry-proto`.

## 0.1.0 (2026-11-27)

The first release on PyPI, as **`agentflight-sdk`** (the name `agentflight` is too close
to an existing PyPI project): `pip install agentflight-sdk` for the SDK,
`pip install "agentflight-sdk[server]"` for the server and viewer. The import name is
still `agentflight`. It contains everything
below (weeks 1-7) plus the changes in this section.

### HTTP API versioning

Every endpoint a client uses is under `/v1`: `POST /v1/spans` (ingest),
`GET /v1/runs`, `GET /v1/runs/{run_id}`, `GET /v1/runs/{run_id}/events/{span_id}` and
`DELETE /v1/runs/{run_id}`. `/health` and `/ready` are unversioned, and the viewer's
`/ui` pages are not an API. From 0.1.0 on, `/v1` is stable:

- **Only additive changes within `/v1`:** new endpoints, new optional request fields or
  query parameters, new response fields and new values where a field is documented as
  open-ended. Clients must ignore response fields they don't know.
- **Nothing is removed, renamed or given a new meaning within `/v1`:** paths, methods,
  required fields, field types, status codes, auth scopes, paging and the span JSON that
  `POST /v1/spans` accepts (including the `agentflight.*` attributes the server reads).
- **A breaking change means `/v2`.** `/v2` would be served next to `/v1` for at least one
  minor release after it ships, and `/v1`'s removal would be announced here under
  Behaviour changes first.
- **Any SDK 0.1+ works with any server 0.1+** as long as both speak `/v1`; the SDK only
  uses `POST /v1/spans`, and the replayer the read endpoints.
- Security fixes are the one exception: if a `/v1` behaviour is unsafe it can change in
  a patch release, and the change is listed here.

The Python API is not covered by this: while AgentFlight is `0.x`, a minor release
(0.2, 0.3, ...) can still change it, and every such change is listed under Behaviour
changes.

### Packaging

- **Version 0.1.0**, read by the build from `agentflight.__version__`. Package metadata
  now has classifiers, keywords, project URLs and the license file; README links and
  images are absolute so they work on PyPI; the sdist holds the source, tests, examples
  and scripts only.
- **Release workflow** (`.github/workflows/release.yml`): pushing a tag `v*` runs the
  full CI suite (`ci.yml`, reused), then builds the sdist and wheel, checks the tag
  matches the version, runs `twine check --strict`, smoke-tests the wheel in a clean venv
  (`scripts/smoke_installed.py`) and only then publishes to PyPI as `agentflight-sdk` with
  Trusted Publishing (environment `pypi`, no stored token).

### Added

- **Bounded on-disk spool (opt-in):** `configure(spool_dir=...)` or
  `AGENTFLIGHT_SPOOL_DIR`. Spans whose export failed in a way that may clear up are kept
  on disk and sent at the start of later exports (including after a restart), oldest
  first, within the attempt cap and with the usual 413 splitting. Bounded by size
  (`spool_max_bytes`, 64 MiB) and age (`spool_max_age_s`, 24 h), private (`0700`/`0600`),
  fail-open (full disk, unwritable directory, corrupt files) and never on the agent's
  thread, so it needs `batch=True`.
- **`agentflight-server migrate [revision]`** applies the database migrations, which now
  ship inside the package (`agentflight/server/migrations`), so a server installed from a
  wheel can create and upgrade its database without a source checkout. `alembic upgrade
  head` from a checkout still works. The Docker image uses the new command.

### Changed

- **Benchmark rerun** with run spans on their own lane (5 repeats): every dropped span
  was recorded on its run and every run closed, also in the tight loop that drops about
  half the spans. The benchmark now reports how many runs the server has with a final
  status.
- **Export errors are reported as `HTTP <status> from <url>`** instead of the httpx
  exception's repr, and other 4xx answers are counted as rejected for good (not spooled).
- **Run spans skip the batch queue.** A run's root span goes to a small lane of its own,
  sent by a dedicated thread as soon as the run ends (with a deadline, the exporter's
  `timeout`), so a run whose other spans were dropped still closes with its status and
  `dropped_spans` instead of showing as `abandoned`. Ending a run never waits on the
  network; `flush()`/`shutdown()` wait for the lane within their timeouts. The queue
  slots that used to be kept for run spans are gone. New:
  `AgentFlightExporter.export_within(spans, deadline_s)`.

## Week 7 (merged in #5)

### Added

- **Configurable batch queue:** `configure(max_queue_size=...)` or
  `AGENTFLIGHT_MAX_QUEUE_SIZE` (then OpenTelemetry's `OTEL_BSP_MAX_QUEUE_SIZE`), passed
  to the batch span processor. The default is unchanged (2048).
- **Dropped spans are counted.** The SDK refuses spans itself when the queue is full
  (instead of OpenTelemetry silently dropping the oldest queued span), counts them, and
  records each run's count on its run span (`agentflight.run.dropped_spans`, best effort:
  spans dropped after the run span ended can't be on it). The total is
  `get_recorder().dropped_spans`.
- **Incomplete recordings are visible.** Runs have `dropped_spans` (migration `0004`, 0
  for existing runs) in `/v1/runs` and run detail, and the viewer's run list and run page
  show "incomplete recording: N spans dropped".
- **Benchmark repeats and ingest rate.** `scripts/bench_overhead.py` now repeats the
  whole benchmark (`--repeats`, default 5) and reports the spread, measures the server's
  ingest rate in spans/s, and counts the spans the SDK dropped. The README's numbers are
  from 5 repeats; the week-6 numbers were a single run.
- **Replay warns about incomplete recordings** as `replay()`/`fork()` start, and
  `Recording` has `dropped_spans` and `incomplete`.

### Changed

- **Split-on-413 retries stop at the first other failure.** A timeout, transport error,
  5xx or credentials error during an export drops the halves not yet sent instead of
  trying each of them. The attempt cap stays.
- **`flush()` and `shutdown()` are bounded by AgentFlight**, not only by OpenTelemetry
  (whose 1.45 `force_flush` ignores its timeout). `shutdown()` takes `timeout_millis`
  (default 30 s). `flush()` returns `False` when it runs out of time.

## Week 6 (merged in #4)

### Added

- **Span tree in the viewer.** The run page nests each span under its parent (siblings in
  start order) and pages in tree order. Spans whose parent is missing start their own
  subtree. The `/v1` API's event order is unchanged.
- **README screenshots** of the run list, run page, span tree and a fork run, under
  `docs/screenshots/`, taken by the browser smoke test.
- **Overhead benchmark.** `scripts/bench_overhead.py` measures what recording adds per
  span (no exporter, serialization only, HTTP with and without batching) and counts what
  the server stored. Results and method are in the README under "Overhead".

### Changed

- **Split-on-413 retries are capped per export.** The exporter makes at most
  `max_export_attempts` requests per export (default `32`, `configure(...)` takes it);
  spans still unsent then are dropped. Each export that drops spans now logs one warning
  with the count, instead of one per failed request.

## Week 5 (merged in #3)

### Behaviour changes

- **A run whose root span ends without a status is now `unknown`, not `ok`.** Nothing
  reported success, so it no longer looks successful. Migration `0003` updates runs stored
  earlier (its downgrade maps them back to `ok`). Runs recorded with the SDK are not
  affected: the SDK always sets `ok` or `error`.
- **API keys must be at least 32 characters.** The server refuses to start if
  `AGENTFLIGHT_API_KEY` or any `AGENTFLIGHT_API_KEYS` key is shorter (the error names the
  setting, never the key). There is still no rate limit on failed keys; long random keys
  are what keep guessing impractical until there is.
- **Runs that stop reporting become `abandoned`, not `running` forever.** A run still
  `running` with no span received for `AGENTFLIGHT_STALE_AFTER_MINUTES` (default `60`,
  `0` turns it off) is shown and filtered as `abandoned`. It is decided when runs are
  read, nothing stored changes, and a late span makes the run `running` again. Clients
  that treat anything other than `running`/`ok`/`error` as unexpected need updating.
- **`GET /v1/runs?status=` is validated.** Allowed values are `running`, `ok`, `error`,
  `unknown` and `abandoned`; anything else gets `422` instead of an empty list.
- **Ingest is bounded.** `POST /v1/spans` answers `413` when a request breaks a size limit
  (body size, spans per batch, attribute size or count, events per span) and stores none
  of it. Span and span event names over 255 characters get `422` (on Postgres they used
  to fail with a database error). The body cap defaults to 16 MiB; all limits are
  configurable; see "Ingest limits" in the README. The SDK's exporter splits a batch in
  half and retries when the server answers `413`, so a big batch isn't dropped whole.
- **Exception messages and stack traces go through the `redact` hook** (keys
  `agentflight.error.message` and `exception.stacktrace`) and are capped at
  `max_attr_chars`. The SDK now builds the OpenTelemetry `exception` span event itself
  instead of calling `span.record_exception()`, so the stored message and stack trace are
  the redacted ones.

### Added

- **Viewer** at `/ui`: run list with filters, run timeline with highlighted failures, and
  an event panel with payloads loaded on demand. Server-rendered with Jinja2 and a
  vendored htmx 2.0.11, under a Content-Security-Policy with no inline script or style.
- **Viewer sign-in** with a key that has the `read` permission, kept as a signed,
  read-only session cookie (`HttpOnly`, `SameSite=Strict`, `Secure` on HTTPS). The
  signing secret is derived from the configured API keys (so it works across workers
  with no setup, and changing a key ends all sessions) unless
  `AGENTFLIGHT_SESSION_SECRET` is set. Sign-in and sign-out posts without a same-host
  `Origin` header are refused. Other new settings: `AGENTFLIGHT_SESSION_HOURS`,
  `AGENTFLIGHT_COOKIE_SECURE`.
- **Scoped API keys:** `AGENTFLIGHT_API_KEYS="<key>:ingest,<key>:read,<key>:read+delete"`
  next to the all-permission `AGENTFLIGHT_API_KEY`.
- **Run filters** on `GET /v1/runs`: `name`, `since_ns`, `until_ns`, `has_errors`,
  `model`, `tool` and `meta=key:value`.
- **Paged run detail:** `GET /v1/runs/{id}` takes `events_limit`, `events_offset` and
  `payloads=false`. The default is unchanged: every event with its payloads.
- `GET /v1/runs/{run_id}/events/{span_id}` returns one event with its payloads.
- Run summaries include `last_seen_ns` and `root_span_id`. Run detail includes
  `events_offset` and `events_limit`, and each event has an `omitted` list.

### Changed

- Run totals (calls, errors, tokens, cost) are stored on the run row and recomputed in SQL
  for every run an ingest batch touches, so listing runs no longer reads their events.
  Migration `0002` adds the columns and backfills them.
- Ingest looks up each batch with one query per table and flushes once, instead of once
  per span.

### Fixed

- SQLite migrations no longer delete events when a batch migration rebuilds the `runs`
  table (foreign keys are turned off while migrating).

## 0.1.0.dev0 (weeks 1-4)

Recorder SDK and OpenTelemetry exporter, ingest API with Postgres and SQLite storage,
API-key auth, retention, truncation and redaction, OpenAI-style and LangGraph
integrations, and deterministic replay and fork.
