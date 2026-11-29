# Changelog

All notable changes to AgentFlight. The HTTP API is versioned by its `/v1` prefix (see
"HTTP API versioning" under 0.1.0); every change that can break a client is listed under
**Behaviour changes**.

## Unreleased

### Added

- **Run diff (Python API):** `agentflight.diff_runs(base, head)` compares two run documents
  (`GET /v1/runs/{id}` responses, or `Recording.run` from a saved recording) and returns a
  `RunDiff`. It reports which spans match, what changed in each pair (status, errors,
  model, inputs, outputs, other attributes, span events, with JSON paths and a capped
  text diff), spans added or removed, and run-level deltas. Timing and usage (tokens,
  cost) are reported but never count as a difference by themselves.
  - A replay or fork is paired with its source run by step index (from
    `agentflight.replay.step`).
  - Other spans are matched through the span tree in three passes: the same name and
    identical input first, then the same name in order, then the same kind.
  - Redacted values are never reported as equal. They come out `unknown`, and only the
    redaction metadata (rule names and counts) is compared. When a value is redacted on
    one side only, neither value is shown. The same applies to
    truncated values whose stored prefixes agree. `RunDiff.status` is `same`,
    `different` or `not_comparable`, and `RunDiff.exit_code(strict=...)` gives the exit
    code a CLI will use.
  - Limits, checked before any work: `DiffOptions(max_spans=10_000,
    max_chars=64 * 1024 * 1024, max_difflib_chars=200_000,
    max_difflib_total_chars=2_000_000)`, all in characters. Going over the span or
    character limit raises `DiffTooLarge`. `max_diff_lines=200` and `max_paths=50` are
    presentation picks (not benchmarked) and are adjustable too. The defaults come from a one-machine benchmark,
    `scripts/bench_diff.py`; results are in `docs/benchmarks/diff-caps-2026-11-29.md`.
- **Run diff on the server:** `GET /v1/runs/{base_id}/diff/{head_id}` (read permission)
  returns `RunDiff.to_dict()` for two stored runs; `payload_diffs=false` skips text diffs.
  An unknown or malformed run id is `404`. Limits are checked before any payload is
  loaded, from the run's span count and one SQL sum of its stored JSON text: `413` over
  `AGENTFLIGHT_MAX_DIFF_SPANS` (default 10,000) or `AGENTFLIGHT_MAX_DIFF_CHARS` (default
  32 Mi, half the library's `max_chars`, chosen from a one-machine memory measurement in
  `docs/benchmarks/diff-memory-2026-11-29.md`, `scripts/bench_diff_memory.py`). At most
  `AGENTFLIGHT_MAX_CONCURRENT_DIFFS` (default 2) diffs run at once per server process
  (so `N` workers allow `N × 2` diffs and `N ×` the memory); more get `429` with
  `Retry-After: 2` straight away. The `413` message gives the run's measured size, the
  limit, and that the count is characters of stored JSON, keys and quotes included.
  Diffs run in worker processes, one per slot (`AGENTFLIGHT_DIFF_PROCESSES=false` for a
  thread), so they don't stall span ingest (one-machine numbers in
  `docs/benchmarks/diff-ingest-2026-11-29.md`, `scripts/bench_diff_ingest.py`); a worker
  that dies is a `503`. A diff of an unfinished run reports `unfinished` and a warning. A
  run diffed with itself is answered from its span ids, without loading payloads.
- **Viewer: compare runs.** `/ui/diff?base=…&head=…` shows matched spans as a tree with
  what changed, added and removed spans, run-level changes, and a panel with a pair's
  values and text diffs (loaded on demand). Values redacted or truncated on either side
  are shown as "not comparable", and a value redacted on one side is shown on neither.
  Replays and forks link to a diff with their source run ("Compare with source run").
  On the run list, "Use as base" picks a run (kept in the URL across paging and filters)
  and "Compare as head" opens the diff. Without both ids the page is a GET form that only
  builds a link; an unknown or malformed id is a 404 page. A span pair's panel loads only
  its two spans (404 if a span isn't in its run) and doesn't take a diff slot. Unfinished
  runs get a banner. Everything recorded is escaped, and the
  Content-Security-Policy is unchanged.
- **`agentflight diff BASE HEAD`** (new `agentflight` command): compares two run ids on a
  server (`--endpoint`/`AGENTFLIGHT_ENDPOINT`, `--api-key`/`AGENTFLIGHT_API_KEY`) or two
  saved runs offline, prints a summary or `--json`, and exits 0 same, 1 different, 3 not
  comparable (1 with `--strict`), 2 on errors (`413` and `429` included). `--no-payloads`
  skips text diffs. A `429` is retried `--retries` times (default 3) honouring
  `Retry-After`; `--local` diffs the fetched runs on this machine; a `404` for the
  endpoint itself is reported as an old server, not a missing run.
- **`Recording.diff(other, options=None)`**: `diff_runs(self.run, other.run, options)`.
- **Run export** (the bundle format is **unstable until 0.4.0**):
  `agentflight-server export [RUN_ID ...] [filters] [-o FILE]` (directly on the
  database, like `cleanup`) and `GET /v1/runs/{id}/export` and `GET /v1/export` (read
  permission) write stored runs to a versioned JSONL bundle (`schema_version: 1`, header,
  run lines followed by their events, an end record with counts and a sha256; optionally
  gzipped). Values are exported as stored, without derived columns or totals. Each run
  has a `content_sha256` over canonical JSON with integral floats written as integers, so
  it is the same on SQLite and Postgres. Each run is read in its own read transaction
  (REPEATABLE READ on Postgres, BEGIN on SQLite), so a run still being recorded exports
  consistently; events are streamed in chunks and spooled per run (in memory up to 8 MiB,
  then an unnamed owner-only temporary file that disappears on close or crash, at most
  `AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES`, 1 GiB, or `--max-spool-bytes`). Linked runs only with
  `--with-children`/`--with-replay-source`, and they count toward the cap: the CLI refuses
  more than `--max-runs` (1,000) runs and says how many matched; the API refuses more
  than `AGENTFLIGHT_MAX_EXPORT_RUNS` (500) with `413` before streaming. Nothing is
  re-redacted unless `--redaction-file` (or `apply_policy=true`) is given; it changes the
  file only and is recorded in the header. The CLI refuses an unmigrated database. The
  format and reader are in `agentflight.bundle`.
- **Run import:** `agentflight-server import FILE|-` (directly on the database) and
  `POST /v1/import` (new **`import` permission**; `ingest` keys can't import, and
  `on_conflict=replace` needs `delete` too) read a bundle into the database.
  - The whole bundle is checked first, writing nothing: the caps
    (`AGENTFLIGHT_MAX_IMPORT_BYTES` 128 MiB decompressed and `AGENTFLIGHT_MAX_IMPORT_RUNS`
    500 over HTTP; `--max-bytes` 4 GiB and `--max-runs` 1,000 on the CLI;
    `AGENTFLIGHT_MAX_BODY_BYTES` per line), an unknown `schema_version`, every run's
    `content_sha256`, the file's `sha256`, and the target's ingest limits. A truncated,
    corrupt, too large or newer bundle is refused with nothing written (CLI exit 2, HTTP
    `400`/`413`).
  - Then one transaction per run (or `--atomic`/`atomic=true` for the whole bundle),
    committed after the stored copy is read back and its hash matches. Totals, event
    columns and the run's fields are recomputed from the events and stored; where the run
    line disagrees (e.g. a time-derived status), the run is still imported and the
    report lists the differences in its `adjustments`.
  - The server's redaction policy is applied as at ingest (reports merged into the
    bundle's map), and the run's hash is taken after it, so a second import is
    `unchanged`.
  - A run id already stored: `--on-conflict skip-identical` (default; different content is
    a `conflict`, not written, with both hashes in the report; over HTTP only for a key
    that also has `read`, an import-only key gets `stored with different content`),
    `replace`, `remap` (every run of the bundle gets a new id keyed on its id and
    `content_sha256`, not the bundle: the same run with the same content is one copy from
    any bundle; changed content is a second copy) or `fail`. With `remap`, a parent run or
    replay source outside the bundle is cleared in the copy (it could name an unrelated
    local run) and kept in `agentflight.import.original_parent_run_id` /
    `agentflight.import.original_replay_source_run` (only a well-formed run id; these
    keys are never redacted, so any other value is dropped).
  - A span id already stored under another run refuses the run, unless that run is a
    copy of the same run and the stored span is the same span (parent span, kind, name,
    start time); events are never overwritten. The check runs in the run's write transaction,
    after the insert (Postgres imports also take an advisory lock). Runs with a NUL
    character are refused on Postgres.
  - One import at a time per server process: a second `POST /v1/import` gets `429` with
    `Retry-After`. The HTTP body (and CLI stdin) is held between the two passes in an
    owner-only, unnamed temporary file, closed on every way out and bounded by the caps.
  - `--dry-run`/`dry_run=true` reports what would happen. The report lists every run as
    imported, unchanged, remapped, replaced, conflict, refused, failed or skipped, with a
    reason. CLI exit 1 (HTTP `409`) when some run isn't stored.
  - Provenance attributes `agentflight.import.bundle_id`, `agentflight.import.imported_at_ns`
    and (remapped runs) `agentflight.import.original_run_id` (plus the two
    `original_*` link keys above when set) are added to the run span,
    protected from redaction and left out of `content_sha256`. Any `agentflight.import.*`
    found in a bundle is discarded. No migration.
- **`POST /v1/spans` responses gain `stripped_attributes` (additive):** ingest (also OTLP)
  removes client-sent `agentflight.import.*` span attributes, which only the importer
  writes, and reports how many.
- **Ingest answers `503` with `Retry-After` when SQLite is locked** (a write waited out the
  busy timeout behind another write, such as an import) instead of `500`, so the SDK
  retries or spools the spans. Any endpoint gets the same answer for that error.
- `agentflight.redaction.merge_reports()` merges two `agentflight.redacted` maps.
- Design for run diff and export/import: `docs/design/run-diff-export.md`.

### Fixed

- **Import: malformed bundles are refused instead of crashing the reader** (each was a
  `500` on `POST /v1/import` and a traceback from the CLI; now a `BundleError`, so `400`
  "import refused, nothing written" and CLI exit 2):
  - a lone UTF-16 surrogate (`"\ud800"`), which raised `UnicodeEncodeError` while hashing;
  - a value nested about 1,500 levels deep, which raised `RecursionError` in
    `bundle.normalize`;
  - a line of 200,000 `[`, which raised `RecursionError` in `json.loads`.
  Bundle lines are limited to 128 levels of nesting (`bundle.MAX_LINE_DEPTH`), checked by
  a linear scan before the line is parsed, and `bundle.normalize`/`bundle.canonical`
  raise `BundleError` themselves. The scan runs only on lines with more than 128 `[`/`{`;
  on one machine it took 0.27 s for a bracket-dense 16 MiB line (`json.loads` of the
  same line: 0.37 s).
- **`POST /v1/import` spools the body before taking the import lock**, so a slow or
  stalled upload no longer makes every other import get `429`. Spill-file writes run in a
  worker thread in 1 MiB batches instead of on the event loop. An aborted or over-cap
  upload closes its spill file and never takes the lock.
- **Ingest could store values the server couldn't read back:**
  - a lone surrogate in an attribute or span event attribute (key or value) was a `500`
    (nothing stored); it is now a `422` naming the attribute (OTLP: that span rejected);
  - a structured attribute value nested deeply was stored, then broke reading the run
    (about 500 levels) and export (about 1,000); values are now limited to 100 levels
    (`422` above that). A run stored before this check with a value deeper than a bundle
    line allows stops the export with a message naming the run;
  - a payload or run metadata string whose JSON would decode to a lone surrogate (e.g.
    `'{"q": "\\ud800"}'`, valid ASCII text) made `GET /v1/runs/{id}` (and ingest, for
    metadata) a `500`. Such strings, and JSON text nested more than 100 levels, are now
    returned as the stored string; redaction re-escapes surrogates in JSON it rewrites.

- **Ingest matched run and span ids with `re.match` and `$`,** so an
  `agentflight.run.parent_run_id` ending in a newline was stored as the run's parent and
  the exported bundle was then refused. Ids are now matched whole (also in the viewer and
  the SDK's parent context).

### Behaviour changes

- Ingest answers `422` for a lone surrogate or an attribute value nested more than 100
  levels (see Fixed). On `POST /v1/spans` these are `422`, not `413` (size limits are
  still `413`).
- A second `POST /v1/import` gets its `429` after its body has been uploaded, not before.

### Changed

- **License:** AgentFlight is now licensed under the Apache License, Version 2.0
  (SPDX `Apache-2.0`) instead of MIT. `LICENSE` holds the full Apache 2.0 text and the
  package metadata declares `license = "Apache-2.0"`. Releases up to and including 0.3.0
  were published under MIT.

- **Bundle format (unstable until 0.4.0):** `content_sha256` now leaves out only the
  named import provenance attributes (`bundle_id`, `imported_at_ns`, `original_run_id`,
  and the new `original_parent_run_id` and `original_replay_source_run`), not every
  `agentflight.import.*` key. Bundles written before with other `agentflight.import.*`
  keys hash differently.

- The viewer's security headers are added by a plain ASGI middleware instead of
  `@app.middleware("http")`, which ended a failed streamed response cleanly; an aborted
  export now reaches the client as an incomplete transfer. An unhandled error under `/ui`
  now also gets them: the middleware sends the `500` itself (Starlette's outermost error
  handler, which sent it before, runs outside the middleware).

- **Behaviour change: SQLite database files use WAL mode** (`PRAGMA journal_mode=WAL`, set
  on every connection; `AGENTFLIGHT_SQLITE_JOURNAL_MODE`, default `wal`, or `delete`,
  `truncate`, `persist`). With the rollback journal, a long read (an export's per-run read
  transaction) made every write wait, and writes failed after the 5 s busy timeout: on
  one machine, exporting a 100,000-span run read for 7.4 s and two ingest requests failed;
  in WAL mode none did (`docs/benchmarks/export-ingest-2026-11-29.md`,
  `scripts/bench_export_ingest.py`). The mode is stored in the file and adds `-wal` and
  `-shm` files beside it. Existing databases are converted on first start (the first
  connection switches the file to WAL, and it stays so). File-copy backups must include
  the `-wal` file, or checkpoint first (`PRAGMA wal_checkpoint(TRUNCATE)`); `sqlite3
  ... ".backup"` is safe while running. Network filesystems (NFS, SMB) are unsupported
  in WAL mode; use a local disk or Postgres. In-memory databases are unchanged.

- SQLite now stores JSON columns with non-ASCII characters as they are (not `\uXXXX`
  escapes), so the diff size count is the same on SQLite and Postgres. Existing rows are
  unchanged.

- The definition of a replay step moved from `agentflight.replayer` to the new
  `agentflight.steps`, so replay and diff share it. `agentflight.replayer.Step` and
  `STEP_KINDS` are still importable from the old place. No behaviour change.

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
