# Run diff and export/import: design

Status: approved (2026-11-29). The bundle format (§2.1), `schema_version: 1`, is stable from 0.4.0 ("Stability" in §2.1). All 12 open questions are resolved (§6). PR 1, the diff core (`agentflight.diff`), implements §1.2 to §1.4 and the limits in §1.3; PR 2 the API, viewer and CLI (§1.6); PR 3 the bundle format and export (§2.1 to §2.3, §2.5 export side, §2.6 export commands). PR 4 import (§2.4, the rest of §2.5 to §2.7); its as-built changes are listed under §5, PR 4.
Written against v0.3.0 (`64f08a8`).

## 0. What the code gives us today (and what this design builds on)

- **Storage.** `runs.id` is the OTel trace id (32 hex). An event's primary key is `(span_id, run_id)`, so span ids only need to be unique within a run. `events.attributes` and `span_events` are JSON (JSONB on Postgres). The stored form keeps payload attributes (`*.messages`, `*.response`, `*.args`, `*.result`, ...) as JSON *strings*, and `event_out()` parses them on the way out.
- **Derived data.** Event columns (`model`, `tool_name`, `tokens_*`, `cost_usd`, `failure_id`) come from attributes via `extract_columns()`. Run totals are always recomputed from the events by `recompute_totals()`, never incremented. Run fields (`name`, `status`, `metadata`, times, `dropped_spans`, `parent_*`) come from the root span in `ingest_spans()`, and the status mapping for non-SDK OTLP roots differs (`unset` means ok).
- **Parent links.** `runs.parent_run_id`, `parent_span_id` and `parent_source` (migration 0005, frozen) are not foreign keys, and the parent may be missing. The same values also sit on the run span as `agentflight.run.parent_*` attributes, which `ingest_spans()` re-derives the columns from.
- **Replay and fork.** These are recorded as a *new run*. Its run span carries `agentflight.replay.source_run`, `.mode` (`replay` or `fork`), `.fork_step`, `.diverged_at`, `.divergence` and `.on_redacted_input`. Every LLM and tool span inside carries `agentflight.replay.step` (the index into the recording's steps) and `agentflight.replay.source` (`cached`, `override` or `live`). The source run is *only* an attribute on the root event; there is no column for it. Steps are defined by `replayer._steps()`: top-level `llm` and `tool` spans (not nested inside another step), in start order.
- **Redaction.** This happens at ingest, before storage (`service.redact_spans`). The server never holds the original of a redacted value. Values are replaced by `[REDACTED:<rule>]` (or `[REDACTION_FAILED]`), or dropped. `agentflight.redacted` is a JSON-string attribute mapping `key | "status_message" | "events[i].key"` to `{rules, count, dropped?, over_cap?}`. `redact_span_parts()` always *replaces* a sender's `agentflight.redacted` with its own. `PROTECTED` attributes (ids, kinds, names, tokens, cost, `agentflight.replay.*`, `agentflight.truncated`, `agentflight.redacted`) are never redacted.
- **Default span names.** The SDK uses `run:<name>`, `llm:<model>` (unless a name is given) and `tool:<name>`. LangGraph uses `graph:`, `node:`, `llm:<model>` and `tool:`. So a model change renames LLM spans, which matters for matching.
- **Surfaces.** The API is `/v1/spans`, `/v1/traces`, `GET/DELETE /v1/runs[/{id}]` and `/v1/runs/{id}/events/{span}`, with the permissions `ingest`, `read` and `delete`. The viewer is htmx under `/ui` (run list, run page with a tree page via `span_tree_order()`, and an event panel). The run page already shows "replay of X · forked at step N · went live at step M". The only CLI is `agentflight-server` (`serve`, `migrate`, `cleanup`), which talks to the database directly via `AGENTFLIGHT_DATABASE_URL`. `Recording.save()` already writes a `GET /v1/runs/{id}` document to a file (used for replay; it is not a portable export).
- **Limits.** `max_body_bytes` (16 MiB), `max_spans_per_batch` (2048), `max_attribute_chars` (262144), and per-span attribute and event counts (1024 each), all enforced by `limits.check_spans`/`BodySizeLimit`.

## 1. Run diff

### 1.1 Shape

There is one pure function, `agentflight.diff.diff_runs(base: dict, head: dict, *, options) -> RunDiff`, in a new module with **no server imports** (like `redaction.py`). Its inputs are two `RunDetail` documents, as returned by `GET /v1/runs/{id}`. That way the server endpoint, the viewer and a client-side CLI all share one implementation, and a diff works on two saved `Recording` files offline.

`RunDiff` contains:
- `base` and `head` summaries; `pairing` (`replay`, `fork` or `generic`, plus the alignment used).
- `run`: field deltas for `status`, `duration_ms`, `event_count`, `llm_calls`, `tool_calls`, `errors`, `error_events`, `tokens_in`, `tokens_out`, `cost_usd` and `dropped_spans`, plus `name` and `metadata` (key-level).
- `warnings`: incomplete recording (`dropped_spans > 0` on either side), truncated or redacted values involved, and span cap hit.
- `pairs`: an ordered list in base-tree order, with unmatched head spans inserted after their matched parent. Each entry is `{base_span_id | null, head_span_id | null, status, match: how, changes: [...]}`, where `status` is one of `same | changed | added | removed | unknown`.

### 1.2 Matching spans between two runs

The alignment runs in order of confidence:

1. **Replay or fork pair (exact).** If `head`'s root has `agentflight.replay.source_run == base.id`, the steps are aligned by index. Base steps come from `replayer._steps()` (factor it out so both use one definition), and head steps are the head spans with `agentflight.replay.step`. Each pair is annotated with the head's `replay.source` (`cached`, `override` or `live`). For a fork, steps `< fork_step` are expected `same`. Any change there is flagged as a bug signal ("cached step differs"); this should not happen, because replay checks inputs. Non-step spans (decision, state, node, error) under the root then go through the generic algorithm (step 2), anchored on the already-paired steps. The same applies if `base` is the replay of `head`: we swap the roles internally and report in the caller's orientation.
2. **Generic tree alignment** (any two runs). The tree is built the same way `span_tree_order()` builds it: orphans and cycle members become extra roots under a virtual root. Spans are then matched top-down, starting with root to root:
   - **Match key** per span: `run` maps to `"run"`; `llm` to `"llm"` (the model is *compared*, not keyed, because the default name `llm:<model>` changes with the model); `tool` to `agentflight.tool.name`; `node` to `agentflight.node.name`; `decision` to `agentflight.decision.name`; `state` to `agentflight.state.key`; everything else to `(kind, name)`.
   - Among the children of two matched parents, children are matched in three passes, each over the siblings the earlier passes left:
     - **(a)** same match key **and identical canonical input** (`llm.messages`+`llm.params`, `tool.args`, `node.input`; spans of kinds without an input field skip this pass). Greedy, in start order: each base child takes the first unmatched head child with the same key and input. A span with a redacted or truncated input never matches in this pass, because its input can't be shown to be identical.
     - **(b)** same match key, by **occurrence index among the remaining same-key siblings** in start order. For example, the 2nd remaining `tool:search` under node X matches the 2nd remaining `tool:search` under X.
     - **(c)** an LCS over the sequence of `kind` values of what is still left, in start order.
   - So a `search("b")` call inserted *before* an existing `search("a")` doesn't push `search("a")` onto it: pass (a) pairs the two `search("a")` calls, and the new call is `added`. Spans still unmatched become `removed` or `added`, and their subtrees are reported as whole units (not recursed).
   - The diff never matches by span id: ids are random per run. The one exception is a run diffed against an imported copy of itself, where ids are equal and the copy is the same run (see 2.4).
3. A run with no root span yet (`root_span_id` null, still arriving) is diffed anyway, with a warning.

### 1.3 What is compared for a matched pair

| Field | Rule |
|---|---|
| status, error | `status`, `status_message`, `agentflight.error.type`, `agentflight.error.message`, `failure_id` presence |
| model | `events.model` (LLM) |
| tokens and cost | `tokens_in`, `tokens_out`, `cost_usd`: base, head and delta, reported in the pair's `usage` (and run totals in `RunDiff.info`). **Informational for every pair, like timing:** usage never makes a pair or run `changed` by itself, so a re-run with identical inputs and outputs but different token counts is `same`. |
| timing | `duration_ms` delta, and start offset from each run's start (`start_time_ns - run.start_time_ns`). Timing alone never makes a pair `changed`; it is reported separately, so replays that only differ in wall time read as `same`. |
| inputs | LLM: `agentflight.llm.messages`, `.params`. Tool: `.tool.args`. Node: `.node.input` |
| outputs | LLM: `.llm.response`. Tool: `.tool.result`. Node: `.node.output`. Decision: `.choice`, `.reason`. State: `.old`, `.new` |
| other attributes | key-level added, removed or changed, ignoring volatile keys: `agentflight.replay.*`, `agentflight.truncated`, `agentflight.redacted` (reported through value status instead) and `otel.*` resource ids |
| span events | count and names. Attribute values follow the same rules |

Values are compared in their **canonical JSON** form (`json.dumps(sort_keys=True)` after `_loads`, the same rule replay uses in `_canonical`). A changed payload is reported as a list of JSON paths (`$.messages[2].content`) with a capped, text-level `difflib` unified diff for strings. Limits, enforced *before* the work, not only on the output:
- **Span count:** at most `max_spans` events per run (setting `AGENTFLIGHT_MAX_DIFF_SPANS`).
- **Stored characters loaded:** at most `max_chars` per run, measured in **characters** (not bytes) as the summed length of stored attribute values, span events and status messages (setting `AGENTFLIGHT_MAX_DIFF_CHARS`). In the pure function, going over either cap raises `DiffTooLarge`; the API maps it to 413. The API checks span count from `runs.event_count` and the character total with one SQL `SUM(LENGTH(...))` query before loading any payload.
- **difflib input:** a string longer than `max_difflib_chars` on either side is not passed to `difflib`. The pair still reports `changed`, with the JSON paths and a `too_large_for_text_diff` flag. This matters because `difflib`'s cost grows faster than linearly with input size, so an output cap alone doesn't bound it.
- **difflib budget per diff:** once one diff has passed `max_difflib_total_chars` characters to `difflib` in total, later text diffs are skipped and flagged the same way. Without this, the byte cap alone would still allow hundreds of strings just under the per-string cap, each paying the full `difflib` cost.
- **Output:** at most `max_diff_lines` text-diff lines per value and `max_paths` JSON paths per value.
- Defaults, chosen from the one-machine benchmark in PR 1 (`docs/benchmarks/diff-caps-2026-11-29.md`):
  - `max_spans` = 10,000: 590.4 ms per diff at 10,000 spans.
  - `max_chars` = 64 Mi characters (library default): 656.3 ms at 53.7 M characters. The server default (`AGENTFLIGHT_MAX_DIFF_CHARS`) is 32 Mi, set in PR 2 from measured server memory; see PR 2 in §5.
  - `max_difflib_chars` = 200,000: 56.3 ms for one pair.
  - `max_difflib_total_chars` = 2,000,000: 876.3 ms for a 60.8 M-character run with 320 large changed strings, vs 17,109.2 ms with no difflib caps.
  - The output caps `max_diff_lines` = 200 and `max_paths` = 50 are **presentation picks, not benchmarked**, and stay adjustable in `DiffOptions`.

### 1.4 Redacted and truncated values (never reveal, never claim equal)

By construction, the database never holds the original of a redacted value, so the diff *cannot* reveal one. The rules are about not *lying*:

- If a key is in `agentflight.redacted` on **either** side, its status is `unknown` with `reason: "redacted"`. Two stored `[REDACTED:openai-key]` strings are *not* `same`, because the originals may differ. The diff reports only the rule names and counts from both maps, for example "base: rules [openai-key] ×1, head: rules [openai-key] ×2". A difference in rules or counts *is* a reportable change (`redaction differs`), because it is derived only from marker metadata.
- A value that was partially masked (pattern rules inside a longer string): we compare the stored strings, which already contain the markers. If they differ outside the markers, the result is `changed`. If they are identical, the result is `unknown (redacted)`, not `same`.
- `[REDACTION_FAILED]` and `dropped` are treated like redacted.
- A value redacted on one side but not the other is `unknown` with reason `redacted on base` (or `head`), and **both values are withheld**: `base` and `head` are null, with no paths and no text diff. Only the redaction info is reported. The plain side is still visible on its own run's page, but the diff never puts it next to a marker. Test: `test_redacted_one_side_withholds_both_values`.
- A truncated value (`agentflight.truncated`) is compared as a string. If the stored prefixes differ, the result is `changed`. If they are equal, it is `unknown (truncated)`.
- Run-level `same` is only claimed if no pair is `unknown`. Otherwise the result reads "no differences found in comparable values; N values not comparable (redacted or truncated)".

### 1.5 Replay or fork as the natural diff pair

- The run page already renders "replay of X" from `replay_info()`. It gains a **"Compare with source run"** link to `/ui/diff?base=X&head=<this>`.
- For a fork, the diff header shows "forked at step N (override)" or "(live)", and the first divergent step (`diverged_at`). The step table is the main view: step index, kind and name, source (`cached`, `override` or `live`), and status.
- Finding *all* replays of a run (a reverse lookup) is not in scope. It needs a JSON query or a column (see §3).

### 1.6 Surfaces

- **API:** `GET /v1/runs/{base_id}/diff/{head_id}` (permission `read`), returning `RunDiff` as JSON. Query parameter: `payload_diffs=true|false` (default true; false returns only statuses and paths). 404 if either run is missing or its id is malformed (never 500). 413 with a clear message if either run is over `AGENTFLIGHT_MAX_DIFF_SPANS` or `AGENTFLIGHT_MAX_DIFF_CHARS`; both are checked before payloads are loaded (§1.3). A small concurrency limit applies (`AGENTFLIGHT_MAX_CONCURRENT_DIFFS`); when it is full the endpoint returns 429 with `Retry-After`. Server defaults are set in PR 2 from measured memory (§5): 10,000 spans, 32 Mi characters (counted in SQL over the stored JSON text, so slightly stricter than `stored_size`), 2 concurrent diffs, `Retry-After: 2`. The concurrency limit is per server process (`N` workers allow `N × 2` diffs and `N ×` the memory); a shared limit would need a cross-process lock and is not built. Diffs run in spawned worker processes, one per slot, because a diff on a server thread stalled span ingest (GIL, and SQLite locking): see `docs/benchmarks/diff-ingest-2026-11-29.md`. A dead worker is a 503. The 413 message gives the measured size, the limit, and that the count is characters of stored JSON, keys and quotes included; SQLite stores JSON without `\uXXXX` escapes so both backends count the same. A diff reports `unfinished` (`running`/`abandoned`) per side, with a warning. A run diffed with itself is answered from its span ids and names (match `same_run`), without loading or counting payloads.
- **Viewer:**
  - `/ui/diff?base=&head=`: the matched pairs as one indented tree (status, kind, name, changed fields, duration delta), rows coloured by status, with counts and a table of run-level changes and informational deltas. By default only pairs that differ or can't be compared are listed (`show=all` lists every pair). The page is computed with `payload_diffs=false`. As built in PR 2, this replaces the two-column layout first proposed: values appear only in the pair panel.
  - Each row loads a pair panel lazily via htmx: `/ui/diff/pair?base=&head=&b=<span>&h=<span>`. It shows each compared field with its reason, JSON paths, the capped text diff and both values. Redacted fields show the redaction info and "not comparable", and no values. As built (PR 2 review), the panel does not recompute the whole-run diff and takes no slot: it loads only the two spans by `(span_id, run_id)` (404 if a span isn't in its run), applies the redaction rule and text-diffs that pair (`diff.diff_pair`). The pairing itself is the input (the row's link names both span ids); from the whole-run match it would only gain the match method, depth, replay step and subtree size, which the page row shows and the panel doesn't.
  - Entry points:
    - "Compare with source run" on replays and forks.
    - "Compare" in the header: `/ui/diff` without both ids is a plain GET form with two run-id inputs (built in PR 2 instead of an input on the run page).
    - Picking two runs on the run list. As first built, Base and Head radio columns with a "Compare selected runs" GET form; changed in PR 2 review because a pick didn't survive paging. Now "Use as base" puts `base=<id>` in the run list URL (kept by the pager and the filter form), and each row's "Compare as head" is a plain link to `/ui/diff?base=&head=`. No state is stored and no CSRF surface is added.
  - Same login and read permission as the rest of `/ui`.
- **CLI (client-side, new):**
  - A new console script, `agentflight`, in the base package. `httpx` is already a dependency, and this needs no server extra.
  - `agentflight diff <base> <head> [--endpoint URL] [--api-key KEY] [--json] [--no-payloads] [--strict]`. As built in PR 2: two run ids are diffed by the server endpoint (so server limits apply and only the diff crosses the network, not both runs); when either argument is a saved run file (`Recording.save` or a `GET /v1/runs/{id}` response; bundle members once PR 3 lands), the stored run is fetched with `GET /v1/runs/{id}` and `diff_runs` runs locally with the library defaults, so two files work offline.
  - Exit codes:
    - `0`: same (no differences, and every value was comparable).
    - `1`: differences found.
    - `2`: error (bad arguments, fetch failed, run too large, server busy, bad file).
    - `3`: no differences found, but some values were not comparable (redacted or truncated).
  - `--strict` turns `3` into `1`, so "not comparable" fails. The CI docs use `agentflight diff --strict <golden> <replay>`.
- **SDK:** `agentflight.diff_runs(...)` and `RunDiff` are exported, and `Recording` gains `.diff(other)`.

## 2. Export / import

### 2.1 Format: versioned JSONL bundle

The bundle is `*.afb.jsonl`, optionally gzipped (`.afb.jsonl.gz`, detected by magic bytes). It has one JSON object per line, UTF-8, `ensure_ascii=false`, and `\n` line endings. It is a streamable format: it is written and read line by line, so nothing is held in memory for the whole bundle.

```
{"type":"header","format":"agentflight-bundle","schema_version":1,"bundle_id":"<uuid4>",
 "exported_at_ns":...,"agentflight_version":"0.4.0","source":{"dialect":"sqlite","db_revision":"0005"},
 "redaction":{"export_policy":null}}
{"type":"run","run":{<runs row: id,name,status,root_span_id,start_time_ns,end_time_ns,metadata,
                     last_seen_ns,dropped_spans,parent_run_id,parent_span_id,parent_source>},
 "event_count":N,"content_sha256":"..."}
{"type":"event","run_id":"...","event":{<events row: span_id,parent_span_id,kind,name,status,
                     status_message,start_time_ns,end_time_ns,attributes,span_events>}}
... (all events of that run follow its run line, in (start_time_ns, span_id) order)
{"type":"end","runs":R,"events":E,"sha256":"<hex of all preceding bytes>"}
```

- **Stored form, not API form.** Attributes are exported exactly as stored, with payloads as JSON strings and `agentflight.redacted`/`agentflight.truncated` intact. This keeps the round trip byte-for-byte at the value level.
- **Derived data is not exported:** event columns (`model`, `tokens_*`, ...) and run totals (`event_count`, `llm_calls`, ..., `cost_usd`). On import, they are recomputed with `extract_columns()` and `recompute_totals()`, so a bundle can't carry totals that disagree with its events.
- **Run fields that ingest would derive are exported verbatim** (status, name, metadata, times, parent_*). Re-deriving them through `ingest_spans()` would get non-SDK OTLP roots wrong, because the `roots` set and `unset`→`ok` mapping aren't recoverable from stored rows.
- **`content_sha256`** is computed per run over the canonical JSON (sorted keys) of the run line's `run` object plus its events, *excluding* `last_seen_ns` and the import provenance attributes (see Q5; as built after PR 4 review: only the named keys `agentflight.import.bundle_id`, `imported_at_ns`, `original_run_id`, not the whole prefix; after the pre-0.4.0 audit also `original_parent_run_id` and `original_replay_source_run`). Canonicalisation is required because Postgres JSONB doesn't preserve key order. The hash is what makes idempotency checks possible (§2.4).
- **Trailer:** `end` with counts and a whole-file hash. A truncated download fails loudly on import ("bundle has no end record") instead of half-importing silently.
- **What checksums do and don't protect.** `sha256` and `content_sha256` detect **corruption and truncation, not tampering**. Anyone who can edit a bundle can recompute the hashes. Bundles are not signed, and signing is a non-goal (§7). This is why import is gated by its own permission (§2.6): a bundle is trusted input.
- **Unknown keys and types:** unknown keys in run or event objects are rejected, and unknown line `type`s are rejected. A `schema_version` newer than the reader is rejected with "upgrade agentflight". Older versions are read through explicit upgraders (none yet).
- **Stability (from 0.4.0):** `schema_version: 1` is stable from 0.4.0. Any change to its fields, line types or `content_sha256` rules gets a new `schema_version`, and later releases keep reading version 1. Two real version 1 bundles written by 0.4.0 are committed as test fixtures: `tests/fixtures/bundle-v1.jsonl` (plain) and `tests/fixtures/bundle-v1.jsonl.gz` (`--gzip`), with three runs (an LLM and tool run with floats and non-ASCII text, its sub-agent run, a failed run; 10 events), generated by `tests/fixtures/make_bundle_v1.py` through the SDK and `agentflight-server export`. They are never regenerated. `tests/test_bundle_v1_fixture.py` pins their three `content_sha256` values and asserts that both files import with exactly those values on SQLite and on Postgres (CI runs it in the SQLite and Postgres suites; with a Postgres URL each test imports into both and compares), that a re-export gives the same values, and that a second import is `unchanged`.
- **Why not reuse the `GET /v1/runs/{id}` document:** it carries derived and paged fields, and payloads in parsed form. It also has no header, version or checksum. `Recording.load` stays as is; the CLI's `diff` accepts both.

### 2.2 What is included

- **Runs and all their events** (spans), with `span_events` (OTel span events), `parent_span_id` links inside the run, and the run's `parent_*` link columns. Redaction metadata comes along because it lives in attributes.
- **Selection:**
  - Explicit run ids.
  - Or the existing `RunFilters` (`--status`, `--name`, `--since`, `--until`, `--model`, `--tool`, `--meta`, `--has-parent`), reusing `list_runs` filtering.
  - `--with-children` follows `parent_run_id` downward (breadth-first, with a seen-set, so cycles are safe).
  - `--with-replay-source` adds each replay's `agentflight.replay.source_run`, so a diff pair travels together.
  - Linked runs that aren't selected are *not* pulled in. The link stays as a dangling id, and the viewer already renders that as "parent not recorded".
- **Not included:** API keys, viewer sessions, settings, the redaction policy file itself, and the source DB's alembic history (only its revision string, for diagnostics).

### 2.3 Redaction is preserved, never undone

- **Export** writes what is stored. Since redaction happens before storage, any value that was redacted is exported as its marker, with its `agentflight.redacted` entry. **An export can never contain the original of a redacted value, because the server doesn't have it.**
- **Runs stored before a policy existed** (or with a looser one) are exported as stored. The policy is **not applied retroactively by default**. This is the same rule as 0.3.0 ("not retroactive"), and the header says `export_policy: null`.
- **Opt-in export-time redaction:** `--redaction-file policy.toml` (CLI) or `?apply_policy=true` (API, using the server's loaded policy) runs `redact_span_parts()` over each event *in the exported copy only*; the database is untouched. The resulting `agentflight.redacted` map is a **merge**: existing entries are kept, and new entries are added or unioned (rules unioned, counts summed). This needs a small `redaction.merge_reports()` helper, because `redact_span_parts()` currently replaces the map. The header records `export_policy: {"rules": [names], "sha256": <policy file hash>}`, and never the patterns.
- **Import** into a server with a redaction policy applies **that server's policy to incoming events**. This is new data entering that server, not retroactive application, and it matches what `/v1/spans` would do. It uses the same merge, so the bundle's original redaction map survives. `on_error` follows the target's `AGENTFLIGHT_REDACTION_ON_ERROR`. With `reject`, a run with any rejected span is not imported at all, and the report names the span ids (never values). A half-imported run would look like a dropped-span recording.
- **Re-applying a policy to a marker is harmless:** the marker text `[REDACTED:x]` doesn't match the presets, and a test pins this.
- **Replay** of an imported run behaves exactly as for a native run: `RedactedInputError` and `ReplayError` come from the same `agentflight.redacted` map.

### 2.4 IDs, collisions, idempotency

- **Span ids never change.** The primary key is `(span_id, run_id)`, so only run ids can collide. (As built, PR 4: because that key lets the same span id sit under two runs, import refuses a run whose span id is stored under another run, unless that run is a copy of the same run; see §5, PR 4.)
- **Hashing under a target policy.** When the target server has a redaction policy, the import first applies that policy to the incoming run **in memory**, including the map merge from §2.3. Only then does it compute `content_sha256` and compare it with the stored run. The bundle's own hash is checked against the bundle's own content first, to detect corruption. Without this order, a second import of the same bundle into a server with a policy would compare the unredacted bundle with the redacted stored copy and report a false `conflict`.
- **`--on-conflict`** applies when a run id from the bundle already exists:
  - `skip-identical` (**default**): if the stored run's `content_sha256` equals the bundle's, it is a no-op, reported `unchanged`. If it differs, the run is **not imported**; it is reported `conflict` and the import exits non-zero. Silently keeping either copy would hide data.
  - `remap`: the run gets a new id.
  - `replace`: delete the existing run and its events, then insert, in one transaction. This needs the `delete` permission on the API path.
  - `fail`: stop at the first existing id.
- **Remapping is deterministic:** `new_id = sha256("agentflight-import:" + bundle_id + ":" + old_id)[:32]`. (As built, PR 4: keyed on `old_id` and the run's `content_sha256` instead of the bundle id, so the same run exported in two bundles is one copy; see §5, PR 4.) Importing the same bundle twice with `remap` therefore produces the same ids, and the second run is `unchanged`. **Idempotency comes without any new table.** If a remapped id already exists with *different* content (a hash mismatch after target redaction), that run is reported as `conflict` and not written. Remap is never applied twice.
- **Remap rewrites references inside the bundle only.** It changes `runs.id` and `events.run_id`. It also changes `runs.parent_run_id` *and* the run span's `agentflight.run.parent_run_id` attribute when the parent is in the bundle (both, so a later re-ingest of the same span can't revert the column). It changes `agentflight.replay.source_run` on the run span when the source is in the bundle. References to runs *outside* the bundle are left untouched.
- **Provenance:** a remapped run's root event gains `agentflight.import.original_run_id` and `agentflight.import.bundle_id`. These two attributes are added to `redaction.PROTECTED`, so the target policy never touches them. That is a code constant, not a schema change. A non-remapped import adds only `agentflight.import.bundle_id`. Should we add even that? See Q5.
- **Atomicity:** each run is imported in its own transaction (insert run, insert events in chunks of 500, the existing `_CHUNK`; `recompute_totals`; commit). A failure rolls back that run only. The report lists `imported | unchanged | remapped | replaced | conflict | rejected` per run. `--atomic` wraps the whole bundle in one transaction, for small bundles.

### 2.5 Size limits and streaming

- **Export:** the server streams `StreamingResponse` / NDJSON, reading events with `yield_per` in `(start_time_ns, span_id)` order. Memory is bounded by one chunk, not one run. There is no size cap on export beyond the selection. `--max-runs` (CLI) and `AGENTFLIGHT_MAX_EXPORT_RUNS` (API; as built, replacing the `limit` first planned) prevent accidental full-database dumps; see §5, PR 3.
- **Import:**
  - **Gzip (and plain) input is read as a stream with caps,** on both the CLI and the API:
    - a total *decompressed* byte cap (`AGENTFLIGHT_MAX_IMPORT_BYTES`, CLI `--max-bytes`), counted while decompressing;
    - a per-line cap (`max_body_bytes`, 16 MiB default), enforced before a line is buffered whole.
    - On the API, the existing `BodySizeLimit` caps only the *compressed* body, so a small high-ratio archive could expand without bound. The decompressed cap closes that gap.
    - When a cap is exceeded, the import stops (413 on the API, exit 2 on the CLI), and the error says which cap and its value. Runs already committed stay, and the report lists them (per-run transactions; `--atomic` rolls back everything). Each event is validated with the target's `limits.span_problem()` (attribute size and count, events per span), because import must not bypass the limits that ingest enforces.
  - An event that breaks a limit rejects its run, and the reason names the span and attribute.
  - A source DB with a *larger* `max_attribute_chars` than the target therefore fails loudly instead of truncating silently. The report says which setting to raise.
- **API import:** `POST /v1/import` accepts the body as NDJSON or gzip. It needs a **new `import` permission**, not `ingest`. Import keeps the bundle's run fields (as built: re-derived from the events and checked against the run line, §5, PR 4) and the bundle's `agentflight.redacted` map, which normal ingest never trusts (ingest always recomputes that map). `replace` additionally needs `delete`. `Permission.IMPORT = "import"` is added to the enum. The full `AGENTFLIGHT_API_KEY` gets it automatically (`ALL_PERMISSIONS = frozenset(Permission)`). A scoped key (`AGENTFLIGHT_API_KEYS`) gets it only if it lists it, for example `k:import` or `k:import+delete`, so existing `ingest` keys can't import. The *compressed* body is capped by the existing `BodySizeLimit` (`max_body_bytes`), and the decompressed size by the cap above. Larger bundles use the CLI, which writes directly to the database.

### 2.6 CLI and API

- **Server CLI** (works directly on `AGENTFLIGHT_DATABASE_URL`, like `cleanup`):
  - `agentflight-server export [RUN_ID ...] [filters] [--with-children] [--with-replay-source] [--redaction-file F] [-o FILE|-]`
  - `agentflight-server import FILE [--on-conflict ...] [--atomic] [--dry-run] [--url URL]`
  - `--dry-run` validates and reports what would happen, writing nothing.
  - Both refuse to run against a database that isn't at head (they check the alembic revision), with a message to run `agentflight-server migrate`.
- **HTTP API:**
  - `GET /v1/runs/{id}/export` (`read`).
  - `GET /v1/export?<filters>` (`read`; same filters as `GET /v1/runs`).
  - `POST /v1/import` (`import`; plus `delete` for `--on-conflict replace`).
  - Media type `application/x-ndjson`.
- **Client CLI:** `agentflight export|import --endpoint`, for remote servers, as thin wrappers over the HTTP API. Deferred to the last PR or later (Q7).

### 2.7 SQLite ↔ Postgres round trips

- **Path:** `AGENTFLIGHT_DATABASE_URL=sqlite:///a.db agentflight-server export -o b.jsonl`, then `agentflight-server import b.jsonl --url postgresql+psycopg://...`.
- **Known dialect differences we handle:**
  - JSONB key order and duplicate keys: canonical hashing handles them.
  - BigInteger nanoseconds: both are 64-bit.
  - Floats (`cost_usd` isn't exported, it is recomputed).
  - **NUL characters:** Postgres JSONB and text reject `\u0000`, while SQLite accepts it. Today a NUL in a span sent to a Postgres server would already fail at ingest. Nothing in the code strips it, but this hasn't been tested. For import, the plan is to detect NULs first and reject the run with a clear message naming the span and attribute (Q6), rather than letting a database error surface.
- **Test:** export from SQLite, import to Postgres, export again; the run lines and `content_sha256` must be identical. Then do the reverse direction. CI already has a Postgres job (`test-postgres`, `postgres:16`) that runs the suite with `AGENTFLIGHT_TEST_DATABASE_URL`. The round-trip test needs *both* engines, so it is skipped unless both URLs are available. In the Postgres job, SQLite is always available.

## 3. Schema impact: **no migration 0006 needed**

Nothing in this design needs a schema change:
- Diff results are computed on read and not stored.
- The bundle carries everything in existing columns and attributes.
- Idempotency uses deterministic remapped ids plus a content hash, so there is no `imports` table.
- Provenance lives in two new *protected attributes*, not columns.
- 0005 stays frozen, untouched.

Options considered and rejected for now (each would be **0006**, if wanted later):
- `runs.replay_source_run_id` (String(32), nullable, indexed), copied from `agentflight.replay.source_run` at ingest and backfilled from root events in the migration. It would enable "list replays of this run" and a "replays" tab. It isn't needed for diffing an explicit pair. Recommendation: defer until someone asks for the reverse lookup.
- An `imports` table (bundle_id, imported_at, counts). This is audit only, and the CLI report covers it.

## 4. Test plan (named tests)

`tests/test_diff.py` (pure function, no server):
- `test_identical_runs_are_same`
- `test_replay_pair_aligns_by_replay_step`
- `test_fork_pair_marks_override_and_live_steps`
- `test_fork_cached_prefix_change_flagged`
- `test_reversed_replay_pair_reports_in_caller_orientation`
- `test_model_change_matches_llm_span_and_reports_model` (default `llm:<model>` names differ)
- `test_inserted_tool_call_does_not_shift_later_matches` (LCS fallback, different kinds)
- `test_same_name_tool_inserted_before_existing_matches_by_input` (pass (a): new `search("b")` before an existing `search("a")`; `search("a")` pairs with `search("a")`, `search("b")` is `added`)
- `test_redacted_input_never_matches_in_input_pass`
- `test_same_key_siblings_matched_by_occurrence`
- `test_unmatched_subtree_reported_once_as_added_or_removed`
- `test_orphan_and_cycle_spans_are_aligned_under_virtual_root`
- `test_timing_only_difference_is_same_with_timing_delta`
- `test_token_cost_and_status_deltas` (usage reported in `usage`/`info`, not as changes)
- `test_token_only_difference_is_same_and_strict_exit_zero`
- `test_error_type_and_message_change`
- `test_payload_change_reports_json_paths`
- `test_payload_diff_is_capped`
- `test_difflib_input_cap_skips_text_diff_but_reports_changed`
- `test_difflib_total_budget_skips_later_text_diffs`
- `test_run_diff_exit_codes_and_strict` (`RunDiff.exit_code()`, the mapping the CLI uses)
- `test_diff_benchmark_runs` (in `test_bench_script.py`: the benchmark script runs end to end with `--quick`)
- `test_span_cap_raises_diff_too_large`
- `test_char_cap_raises_diff_too_large`
- `test_redacted_both_sides_is_unknown_not_same`
- `test_redaction_rule_difference_is_reported_from_map_only`
- `test_redacted_one_side_withholds_both_values`
- `test_partially_masked_string_equal_is_unknown`
- `test_redaction_failed_and_dropped_treated_as_redacted`
- `test_truncated_equal_prefix_is_unknown`
- `test_run_level_same_not_claimed_when_any_unknown`
- `test_incomplete_recording_warns`
- `test_diff_output_never_contains_text_absent_from_both_runs` (property-style: every string in the diff output is a substring of a stored value or fixed label text)

`tests/test_diff_api.py` / viewer:
- `test_diff_endpoint_requires_read`
- `test_diff_endpoint_404_for_missing_run`
- `test_diff_endpoint_413_over_max_diff_spans`
- `test_diff_endpoint_413_over_max_diff_chars_before_loading_payloads`
- `test_diff_endpoint_concurrency_limit_returns_429`
- `test_diff_endpoint_matches_pure_function`
- `test_viewer_compare_with_source_link_on_replay`
- `test_viewer_diff_page_renders_redacted_as_not_comparable`
- `test_viewer_run_list_compare_form`
- `test_cli_diff_exit_codes` (0 same, 1 differences, 2 error, 3 not comparable)
- `test_cli_diff_strict_fails_on_unknown`
- `test_cli_diff_accepts_saved_recordings`

`tests/test_export_import.py`:
- `test_export_bundle_header_and_trailer`
- `test_export_is_stored_form_without_derived_columns`
- `test_export_streams_in_chunks` (asserts `yield_per` is used and memory is bounded by chunk, via a large synthetic run; no fixed timing)
- `test_export_with_children_follows_parent_links_cycle_safe`
- `test_export_with_replay_source`
- `test_export_never_contains_redacted_originals` (ingest with policy, export, original secret string absent from file bytes)
- `test_export_not_retroactive_by_default`
- `test_export_redaction_file_merges_maps_and_leaves_db_untouched`
- `test_import_recomputes_columns_and_totals`
- `test_import_preserves_otlp_root_status` (an `unset` root from OTLP stays `ok`)
- `test_import_same_bundle_twice_is_unchanged`
- `test_import_conflict_on_differing_content_by_default`
- `test_import_remap_is_deterministic_and_rewrites_parent_and_replay_source`
- `test_import_remap_leaves_external_references` (as built after the audit: `test_import_remap_clears_external_references_and_keeps_them_as_provenance`)
- `test_import_replace_needs_delete_permission`
- `test_import_requires_import_permission_not_ingest`
- `test_import_same_bundle_twice_with_target_policy_is_unchanged`
- `test_import_remapped_id_existing_with_different_content_is_conflict`
- `test_import_applies_target_policy_and_keeps_source_redaction_map`
- `test_import_reject_mode_skips_whole_run`
- `test_reapplying_policy_to_markers_is_noop`
- `test_import_enforces_target_limits`
- `test_import_rejects_truncated_bundle_without_end`
- `test_import_rejects_checksum_mismatch`
- `test_import_rejects_newer_schema_version`
- `test_import_rejects_unknown_keys`
- `test_import_rejects_nul_on_postgres_with_message`
- `test_import_refuses_unmigrated_database`
- `test_import_dry_run_writes_nothing`
- `test_import_api_body_limit`
- `test_import_gzip_bomb_hits_decompressed_cap_api` (a small high-ratio archive)
- `test_import_gzip_bomb_hits_decompressed_cap_cli`
- `test_import_line_cap_enforced_while_streaming`
- `test_imported_run_replays_like_original` (`RedactedInputError` is still raised for a redacted input)
- `test_imported_parent_link_renders_in_viewer`
- `test_sqlite_postgres_round_trip_hash_stable` (skipped unless a Postgres URL is set)
- `test_postgres_sqlite_round_trip_hash_stable` (likewise)
- `test_fixture_imports_with_the_same_content_sha256_on_sqlite_and_postgres` (0.4.0: the committed `tests/fixtures/bundle-v1.jsonl` and `.jsonl.gz`, pinned hashes; see §2.1)

## 5. PR split

Each PR has its own CHANGELOG entry and README section; behaviour changes are listed.

1. **Diff core:** `agentflight/diff.py` with `_steps()` factored out of `replayer` (no behaviour change, covered by the existing replay tests), the three-pass sibling matching, the redaction and truncation `unknown` rules, and the span, byte and difflib-input caps. Plus `test_diff.py`, and a one-machine benchmark (`scripts/bench_diff.py`, results in `docs/benchmarks/`) that sets the default caps. No server or API changes.
2. **Diff surfaces:** the `GET /v1/runs/{a}/diff/{b}` endpoint, the `AGENTFLIGHT_MAX_DIFF_SPANS` and `AGENTFLIGHT_MAX_DIFF_CHARS` settings, viewer pages and links, the `agentflight diff` console script, and `Recording.diff()`.
   - **Memory gate:** PR 2 measures the server's peak memory for loading and diffing two runs at the caps (one machine, labelled so). **PR 2 does not merge with the 64 Mi-character default unmeasured.** The server default may be lower than the library default (`DiffOptions.max_chars`). Done: `docs/benchmarks/diff-memory-2026-11-29.md` (`scripts/bench_diff_memory.py`, SQLite and Postgres). Two 64 Mi runs added about 203 to 278 MiB per diff (1,001 and 10,001 spans); the server default is 32 Mi (about 106 to 182 MiB per diff measured), with 2 concurrent diffs.
   - **Concurrency:** a small limit on concurrent diffs (`AGENTFLIGHT_MAX_CONCURRENT_DIFFS`), returning 429 with `Retry-After` when it is full, so a few large diffs can't exhaust server memory.
3. **Bundle format and export:** format module (`agentflight/bundle.py`, pure: writer, reader, hashing, validation), `redaction.merge_reports()`, `agentflight-server export`, and the `GET /v1/runs/{id}/export` and `GET /v1/export` endpoints.
   - As built (after review): the run line comes before its events but carries their count and hash, so export reads each run twice (hash, then write), both inside **one read transaction per run**: REPEATABLE READ on Postgres, an explicit deferred `BEGIN` on SQLite. No transaction spans the whole export. A run's lines are spooled (8 MiB in memory, then a temp file) and sent after its transaction ends, so a slow client never holds a transaction or SQLite's read lock. A hash mismatch between the passes is still checked ("run changed during export, retry") as a safety net. With SQLite's rollback journal, writers wait while one run is read (about 0.7 s for a 10,000-span, 32 Mi run on one machine; the busy timeout is 5 s). A 100,000-span run read for 7.4 s and ingest requests failed, so after PR 3 SQLite files default to WAL mode (`AGENTFLIGHT_SQLITE_JOURNAL_MODE`), where ingest kept working during the read (`docs/benchmarks/export-ingest-2026-11-29.md`). The spool's temporary file is owner-only and unnamed (gone on close or crash) and capped by `AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES` (1 GiB). Run caps: CLI `--max-runs` 1,000 by default, API `AGENTFLIGHT_MAX_EXPORT_RUNS` 500.
   - Linked runs (`--with-children`, `--with-replay-source`) are followed repeatedly until nothing new is found, both kinds from every added run. They count toward the cap: the CLI's `--max-runs` (default 1,000; the error gives the number matched and the flag) and the server's `AGENTFLIGHT_MAX_EXPORT_RUNS` (default 500) for `GET /v1/export`, which is refused with 413 before streaming. Explicit run ids are not capped; the runs they pull in are. `GET /v1/export` has no `limit`/`offset` (changed from the plan above): it exports every matching run, under the cap.
   - Canonical hashing writes every integral float as an integer (by its shortest decimal form, so `1e300` is 10^300, as JSONB keeps it) and `-0.0` as `0`, and refuses NaN/Infinity, so SQLite and Postgres hash the same. `--since` is inclusive and `--until` exclusive, on the run's start time. The API sets `Content-Type` and a `Content-Disposition` filename. An export that fails mid-stream (reject-mode redaction) ends the HTTP response without the final chunk.
   - **The bundle format is unstable until 0.4.0.** (Released: stable from 0.4.0, with committed v1 fixtures; see "Stability" in §2.1.)
   - **For PR 4, a stated rule for "same run id, different content hash":** the usual cause is a run exported while still open (or one that kept receiving spans), then exported again later. Proposed rule: under the default `skip-identical` the import reports `conflict`, writes nothing for that run, and exits non-zero, with both hashes and both runs' `status`/`last_seen_ns`/`event_count` in the report so the cause is visible; the bundle header and run line say whether the run was still `running` when exported. `replace` (with `delete`) takes the bundle's copy; `remap` keeps both. No automatic "newer wins", because the stored copy may be the more complete one.
   - The reader's validation tests are named `test_read_*` here (truncated, checksum, newer schema, unknown keys, size caps); the `test_import_*` tests in §4 come with import in PR 4.
4. **Import:** `service.import_runs`, conflict policies, remapping, target-policy application, limits and NUL check, `agentflight-server import`, `POST /v1/import`, the new protected attributes, and the round-trip tests.
   - As built: the code is `agentflight/server/importer.py` (`import_bundle`), not `service.import_runs`. The bundle is read **twice**. Pass 1 writes nothing: caps, format, `schema_version`, every `content_sha256` and the file `sha256`, the target's span limits, and each run against its own events. A bundle failing here is refused whole (CLI exit 2, HTTP 400/413). Pass 2 writes one transaction per run, committing a run only after the reader has verified its hash and the stored copy, read back, hashes the same. stdin and HTTP bodies are first copied to an owner-only unnamed temporary file.
   - **Run fields are derived, not verbatim:** name, status, root span, start and end time, metadata, dropped spans and parent run are derived from the events exactly as ingest would, and the derived values are stored. A run line that disagrees doesn't refuse the run (time-derived statuses and future derivation changes would make valid bundles unimportable; the hashes already catch corruption): the report lists each difference in the run's `adjustments`. `last_seen_ns` is kept, clamped to now. Totals and event columns are recomputed.
   - **Span ids:** a span id already stored under a different run refuses the run (never upserted). Exception: copies of the same run (a remapped copy and its original, linked by `agentflight.import.original_run_id`) may share span ids. After the pre-0.4.0 audit the exception also needs the stored span to be the same span (parent span, kind, name, start time): the lineage is the bundle's run id, which a bundle can set to any stored run's id. A content-hash match was considered and rejected: equal content is already `unchanged`, so it would refuse every copy that kept recording, the case remap exists for. The check runs in the run's write transaction after its events are inserted (SQLite: the transaction holds the write lock; Postgres: imports take `pg_advisory_xact_lock`), so nothing can land between check and commit.
   - **`remap` remaps the whole bundle:** every run gets a new id, not only runs whose id exists, so parent and replay-source links inside the bundle stay consistent. Links to runs outside the bundle are cleared in the copy and the bundle's value kept in `agentflight.import.original_parent_run_id` / `original_replay_source_run` (protected, outside the hash), since the old id may name an unrelated local run (pre-0.4.0 audit). Conflict reasons over HTTP describe the stored run only to a key that also has `read`. The id is `sha256("agentflight-import:" + old_id + ":" + content_sha256)[:32]`, keyed on the run and its content, not on the bundle: the same run with the same content is one copy from any bundle (a second import is `unchanged`); changed content is a second copy.
   - **Provenance keys:** ingest strips client-sent `agentflight.import.*` attributes (count in the `/v1/spans` response, `stripped_attributes`); import discards any found in a bundle and writes its own; only the named keys (three, five after the pre-0.4.0 audit) are protected and left out of the hash.
   - **SQLite and concurrency:** the lock is per run, so the risk is the largest single run. A write that waits out the busy timeout answers `503` with `Retry-After` instead of `500`. One HTTP import at a time per process (`429` with `Retry-After` for a second). As built after the pre-0.4.0 audit: the body is spooled first (spill-file writes in a worker thread, 1 MiB batches) and the lock is taken after, so a slow upload can't block other imports; an aborted or over-cap upload never takes the lock. Reader input that used to crash is a `BundleError` (`400`): lines nested more than 128 levels (`bundle.MAX_LINE_DEPTH`, checked by a linear bracket scan before `json.loads`), and lone UTF-16 surrogates. Ingest refuses lone surrogates and attribute values nested more than 100 levels (`jsonsafe.MAX_DEPTH`), so every stored value fits a bundle line (100 + at most 5 envelope levels ≤ 128). As released in 0.4.0, only the offending span is refused: `POST /v1/spans` answers `202` with it counted in `rejected` and named in `error_message`, and stores the rest of the batch (OTLP: that span counted in `partial_success`).
   - **Follow-up (not in PR 4):** shape-validate `agentflight.replay.*` at ingest (ids and bounded values only), so those protected attributes can't carry free text past redaction.
   - `fail` stops at the first stored id, even an identical one. `--atomic` is implemented. Provenance: `agentflight.import.bundle_id` and `agentflight.import.imported_at_ns` on every imported run, plus `original_run_id` when remapped (exact keys in `redaction.PROTECTED`, excluded from the hash). Caps: HTTP `AGENTFLIGHT_MAX_IMPORT_BYTES` 128 MiB (an HTTP import runs in the server, and on SQLite one run holds the write lock about 18 ms per MiB on one machine: `docs/benchmarks/import-sqlite-2026-11-29.md`) and `AGENTFLIGHT_MAX_IMPORT_RUNS` 500; CLI `--max-bytes` 4 GiB and `--max-runs` 1,000. No migration.
5. **(Optional)** client-side `agentflight export/import --endpoint`.

Release: 0.4.0 after PR 4. Diff and export alone don't need a migration, so the cross-version promise (0.3.0 SDK ↔ 0.4.0 server) is unchanged.

## 6. Resolved questions (all 12 accepted as recommended)

1. **Should diff run server-side, client-side or both?** Both, from one pure function.
2. **Should timing differences make a pair `changed`?** No, they are reported separately.
3. **Should export apply the current redaction policy by default?** No, only with opt-in `--redaction-file`/`apply_policy`, recorded in the header.
4. **Should import apply the target server's policy?** Yes, merging maps. Hashing happens after that redaction (§2.4).
5. **Should a non-remapped import add an `agentflight.import.bundle_id` attribute?** Yes. It is protected from redaction and excluded from the content hash.
6. **How should NULs be handled when importing into Postgres?** Reject the run with a clear message. The same gap at ingest is a separate issue, to be filed after a test confirms it.
7. **Do we need a client-side export/import CLI now?** No, it is deferred to PR 5.
8. **What should the default `--on-conflict` be?** `skip-identical`, with a conflict error on differing content.
9. **Should export pull in linked runs automatically?** No, only with explicit `--with-children`/`--with-replay-source`.
10. **Should we add 0006 for `replay_source_run_id` now?** No, deferred.
11. **Is JSONL the right format?** Yes, JSONL with optional gzip.
12. **What should the diff caps default to?** Values set from the PR 1 one-machine benchmark (span count, stored bytes, difflib input).

## 7. Non-goals

- Diffing more than two runs (N-way or "diff against the last 10 runs"), or aggregate regression dashboards.
- Semantic or LLM-judged output comparison. The comparison is structural and textual only.
- Storing diff results, or alerting on them.
- Un-redacting anything, or keeping originals anywhere (no "reveal" permission).
- Retroactively redacting stored runs in the database. Export-time redaction changes only the file.
- Importing foreign formats (raw OTLP files, LangSmith, or other tools' exports). OTLP ingest already exists for live data.
- Exporting server configuration, keys or sessions.
- Signing or authenticating bundles. Checksums detect corruption and truncation only; import is gated by the `import` permission instead.
- Partial-run import or merging two runs into one.
- Schema changes. If one turns out to be needed, it goes in 0006+, and 0005 stays frozen.
