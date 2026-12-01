# Agents view and cached-input tokens (0.5.0)

Status: implemented in 0.5.0.

## 1. Decisions

| Topic | Decision |
| --- | --- |
| What is an agent | A `node` span with **`agentflight.agent.name`** (required marker), or whose `agentflight.agent.name` was removed by server-side redaction (listed in its `agentflight.redacted` report). Linked child runs (`runs.parent_run_id`) are separate `run` boxes. Plain nodes are boxes only with `all_nodes`. |
| Attributes | `agentflight.agent.name` (required), `.task`, `.model`, `.launch_span_id` (optional), prompt/output in `agentflight.node.input` / `agentflight.node.output`. `agentflight.agent.*` is **not** protected from redaction. |
| Parent agent | Nearest agent ancestor through `parent_span_id`; else the nearest agent at or above the span named by `launch_span_id`; else `main` (the run). Both hook shapes (agent under the launching tool span; agent under the run root with `launch_span_id`) are supported and tested, as are a dangling `launch_span_id`, a self-reference and cycles (ignored, the agent goes to `main`). |
| Spans whose parent isn't stored | Grouped by the missing parent span id as a `pending` box ("node not received yet", status `running`, id only) under `main`. Counted in `main`'s totals, never dropped. When the parent arrives they move to its owner. |
| Roll-ups | Computed when read (no stored roll-up columns): a skeleton query of plain columns, plus JSON extraction of the agent keys, `agentflight.redacted` and `agentflight.truncated` on `node` rows only. Each span belongs to its nearest agent ancestor (memoised, cycle-safe); totals are inclusive over sub-agents, and each box also has **own** totals (its spans without its sub-agents' subtrees; plain node boxes count toward their agent) and `share` / `own_share` of the run's tokens. The "most own tokens" headline and `sort=tokens` use own tokens, so a parent doesn't outrank its workers by including them. Own totals of all boxes add up to the run's. `errors` = distinct failures (`failure_id`, else the span), as in `recompute_totals`. `main` = the run's stored totals (tested). |
| Child runs | Up to 50 linked runs, each a `run` box under the owner of its `parent_span_id` (else `main`), with its **own** stored totals, **not** added to the parent run's boxes. |
| Cap | `AGENTFLIGHT_MAX_AGENT_VIEW_SPANS`, default `50000`. Above it: API `413`, page explains and links to the timeline. |
| Cached tokens | `agentflight.llm.cache_read_tokens` / `agentflight.llm.cache_write_tokens`: sub-counts of `agentflight.llm.tokens_in`, which is the **total input including cache**. Non-negative ints only (≤ 2^63-1); anything else ignored, never coerced to 0; absent = not recorded (`null`). Both keys protected. New input = `tokens_in - read - write`, clamped at 0 and flagged `cache_counts_exceed_input`. |
| Provider conventions | SDK `normalize_usage`: Anthropic (`input_tokens` excludes cache) → summed; OpenAI Chat (`prompt_tokens` includes cache) → kept, `prompt_tokens_details.cached_tokens` = read; OpenAI Responses (`input_tokens_details.cached_tokens`) and LangChain (`input_token_details.cache_read` / `cache_creation`) likewise. Both conventions tested. |
| Storage | Migration **0006**: nullable BIGINT `tokens_cache_read` / `tokens_cache_write` on `events` and `runs`, batched backfill (5,000 events / 500 runs per UPDATE, one transaction each). Derived columns are recomputed at ingest and import. Bundle `schema_version` stays **1** (bundles carry attributes only); `test_bundle_v1_fixture.py` passes unchanged on SQLite and Postgres 17. |
| Viewer | Tab "Agents" on the run page; summary bar; sort (start / tokens / errors); "show all nodes"; boxes in a tree with CSS connector lines and an SVG token-share bar; no JavaScript, no inline style, CSP unchanged. The tab is on **every** run page. Empty state (every run recorded before 0.5.0): "No agents recorded in this run", the `main` box with the run's totals, and a "show all nodes" link when the run has plain node spans. Click-through: `/ui/runs/{id}?span=<span_id>`, the subtree timeline with the agent's prompt and final output, in a header card with the same status classes as the box (`t-<type> s-<status> [recovered]`, red border for `error`). Nothing depends on the launching tool's name (`Agent`, `Task`, ...). |
| API | `GET /v1/runs/{id}/agents` (read). `all_nodes`, `sort`. `404` unknown/malformed, `413` over the cap. |
| `/ui/diff` agents summary | Deferred to 0.5.1. |

## 2. Attribute table

| Attribute | Required | Type | Protected | Meaning |
| --- | --- | --- | --- | --- |
| `agentflight.kind` | yes | `"node"` | yes | An agent is a node span |
| `agentflight.agent.name` | **yes** (marker) | string | no | Agent name; a node with it is an agent |
| `agentflight.agent.task` | no | string | no | Short human title of the task |
| `agentflight.agent.model` | no | string | no | Model it ran on; if unset the model of its own first LLM span is shown, "(inferred)" |
| `agentflight.agent.launch_span_id` | no | 16 hex chars | no | Span id of the launching tool call / step, when the agent span isn't under it |
| `agentflight.node.input` | no | JSON string | no | Prompt / assignment |
| `agentflight.node.output` | no | JSON string | no | Final output / report |
| `agentflight.node.name` | no | string | yes | As for any node (SDK: the agent name) |
| `agentflight.llm.tokens_in` | no | int ≥ 0 | yes | **Total** input tokens, cached included |
| `agentflight.llm.cache_read_tokens` | no | int ≥ 0 | yes | Sub-count: input read from the prompt cache |
| `agentflight.llm.cache_write_tokens` | no | int ≥ 0 | yes | Sub-count: input written to the prompt cache |

The span name is `agent:<name>` in the SDK; span names are structural and never redacted.

SDK: `agentflight.agent(name, *, task=None, model=None, launch_span_id=None, input=None)`
yields an `AgentHandle` (`.span_id`, `.input`, `.output`). LangGraph:
`AgentFlightCallbackHandler(agent_nodes=<names> | (name, metadata) -> bool)`; task/model
from metadata keys `agentflight.agent.task` / `agentflight.agent.model`, else the model of
the node's first model call.

## 3. Page (`/ui/runs/{id}/agents`)

```
Runs / <run id> / agents
refactor-auth · Claude Code session  [running]
[Timeline] [Agents]
10 agents · 1 failed: test-runner · most own tokens: db-migrator — 247.6k (28% of run)
  (without sub-agents) · 1 running group (node not received yet) · 1 linked run (own
  totals, not in main's)
Sort: start · tokens · errors | show all nodes

main  refactor-auth · Claude Code session                         [running]   —
  in 858.1k / out 16.6k incl. sub-agents  new input 72.7k · cache read 764.5k · ...
  own in 136.1k / out 4.06k · 2 LLM · 6 tools   16% of run own · 100% with sub-agents
 ├ Explore  Map the auth module and its callers      claude-sonnet-4 [ok] 30.00 s
 │   in 126.0k / out 1.80k  new input 14.4k · ...  launched from tool:Agent  15% of run ▇▁▁
 ├ test-runner  Run the auth test suite   (red border) claude-sonnet-4 [error]
 │   ... 2 failures · 3 tests failed in tests/test_sessions.py
 ├ code-reviewer  Review the diff for regressions
 │  └ ┆ lint-fix (sub-run)  [separate run]  own totals
 ├ implementer  Implement token rotation   incl. 2 sub-agents · launched from tool:Agent
 │  │ in 371.0k / out 6.10k incl. sub-agents ...
 │  │ own in 112.0k / out 1.60k · 4 LLM · 14 tools   13% of run own · 43% with sub-agents
 │  ├ db-migrator   Write migration 0007 for session tokens   claude-haiku-4  28% of run
 │  └ docs-writer                                   claude-haiku-4 (inferred)
 ├ security-audit  Audit token storage
 │  └ dependency-scan  Check auth dependencies for CVEs
 ├ general-purpose  Summarise findings <script>… (escaped text)
 └ agent <missing span id>  [node not received yet]               [running]

Run with no agents (e.g. recorded by 0.4.x):
main  <run name>   in 3.00k / out 150 · 3 LLM ...
No agents recorded in this run
  Agents are node spans marked with agentflight.agent.name ... Runs recorded before
  0.5.0 have none; everything the run recorded is in the main box above and on the
  timeline.
  This run has 3 plain node spans: show all nodes.
```

Each box links to `/ui/runs/{id}?span=<span_id>` (pending: the missing id; run: the
child run). Real Chromium screenshot of this run: `docs/screenshots/agents-view.png`.

## 4. API shape (`GET /v1/runs/{id}/agents`)

Top level: `run_id`, `run_name`, `status`, `span_count`, `agent_count`, `pending_count`,
`node_count` (node boxes shown), `plain_node_count` (node spans that aren't agents), `child_run_count`, `child_runs_shown`, `all_nodes`, `sort`, `agents`.
`agents` is a list in tree order; each box has `id`, `type` (`root` | `agent` | `node` |
`pending` | `run`), `parent`, `depth`, `span_id`, `run_id`, `name`, `task`, `model`,
`model_inferred`, `launch_span_id`, `launched_from`, `status`, `status_message`,
`start_time_ns`, `end_time_ns`, `duration_ms`, `tokens_in`, `tokens_out`,
`tokens_cache_read`, `tokens_cache_write`, `tokens_new_input`,
`cache_counts_exceed_input`, `llm_calls`, `tool_calls`, `errors`, `error_events`,
`span_count`, `tokens` (in + out) — all **inclusive** of sub-agents — then `own` (the same
count keys for the box's own spans), `share` and `own_share` (inclusive and own tokens as a
fraction of the run's, 0-1; `null` for linked runs, whose totals aren't part of this
run's), `redacted`, `truncated`, `sub_agents`. Agent status: the span's status; an
agent span without an end is `running` while the run is running, else `unknown`.

## 5. Measurements (one machine)

Linux x86_64, Intel Xeon, 8 CPUs, 15 GiB RAM, CPython 3.13.5, SQLAlchemy 2.1.9, SQLite
3.46.1 (file, WAL), PostgreSQL 17.12 (local). Scripts and raw JSON in the repo
(`scripts/bench_agents.py`, `scripts/bench_migration_0006.py`, `docs/benchmarks/*-2026-11-30.*`).

**Agents view read time**, median / p95 / max ms (10k: 25 repeats, 50k: 10, after 3 warm-ups):

| Spans | | SQLite | Postgres 17 |
| --- | --- | --- | --- |
| 10,000 (16.6 M chars) | agents view | 64.6 / 66.7 / 109.1 | 45.3 / 49.0 / 90.5 |
| | show all nodes | 71.4 / 77.4 / 110.7 | 56.0 / 64.9 / 110.5 |
| | ref. `span_tree_order` | 22.1 / 24.8 / 61.3 | 15.6 / 16.2 / 56.5 |
| 50,000 (82.8 M chars) | agents view | 339.5 / 350.7 / 433.7 | 282.5 / 309.7 / 336.8 |
| | show all nodes | 398.9 / 468.5 / 476.4 | 335.3 / 403.0 / 414.6 |
| | ref. `span_tree_order` | 130.6 / 194.1 / 206.4 | 104.6 / 170.3 / 175.3 |

(The draft's prototype measured 30.8 / 20.6 ms at 10k on the same machine; the shipped
code also reads the redaction and truncation reports, builds the full box list and own
totals. Measured on the code with own totals.)

**Migration 0006 backfill, 1,000,000 events** (2,000 runs, 339,691 llm events with cache
keys, 1.66 GB SQLite / 1.64 GB Postgres), with a writer and a reader each every 50 ms:

| | SQLite | Postgres 17 |
| --- | --- | --- |
| `upgrade 0006` total | 10.99 s | 30.48 s |
| Event batches × size | 200 × 5,000 | 200 × 5,000 |
| Event batch (= SQLite write-lock hold) median / p95 / p99 / max | 47.8 / 70.5 / 96.1 / 121.3 ms | 61.2 / 452.3 / 480.4 / 975.8 ms |
| Run batches × size, median / max | 5 × 500, 171.5 / 188.4 ms | 6 × 500, 693.3 / 792.7 ms |
| Concurrent writer: n, median / p95 / p99 / max, errors | 163, 1.72 / 36.2 / 180.1 / 745.3 ms, 0 | 548, 3.88 / 10.2 / 29.4 / 61.5 ms, 0 |
| Concurrent reader: n, median / p95 / max, errors | 215, 0.26 / 0.37 / 1.23 ms, 0 | 591, 0.96 / 2.01 / 55.3 ms, 0 |
| `downgrade 0005` | 28.8 s (rebuilds both tables: ~29 s per 1M events) | 0.02 s |

Readers and writers interleave with the backfill on both. On SQLite the busy handler's
polling can miss gaps between batches, so the worst write waited 745 ms (5 s busy
timeout, no failures).

## 6. Tests

- `test_agents.py` (API: both hook shapes, dangling / self / cyclic launch ids, pending
  groups, child runs, totals = run totals, redacted name still an agent, `agent.*` not
  protected, 404/413 (API and page)/permissions, sort, all_nodes), `test_agents_viewer.py`
  (tab, empty state, escaping, no inline style, `?span=` subtree + load-more, 404s, CSP
  headers), `test_cache_tokens.py`
  (both conventions, normalisation, invalid values, columns, run sums, export/import
  recompute), `test_sdk_agent.py`, LangGraph `agent_nodes` and cache tests, migration
  0006 backfill/downgrade, and a real-Chromium test of `/agents` and `?span=` with no CSP
  violations or console errors.
- Own vs inclusive (0.5.0 review): a nested chain where the child has more own tokens
  than its parent, own totals adding up to the run's, shares, own totals with "show all
  nodes", `sort=tokens` and the headline on own tokens; launching tools named `Task`,
  `Agent` and anything else; a 0.4.x-style run (node spans, no agent name) gets the
  "No agents recorded" state with "show all nodes"; the subtree header card's status
  classes (error, recovered, plain span, pending) match the boxes, and in Chromium the
  failed agent's card has the same computed red border and background as its box; OTLP
  `gen_ai.usage` cache attributes stay unmapped and input tokens are stored as reported.
- `scripts/smoke_release.py` (0.5.0+): agents API and pages on an installed build.
- Full suite on SQLite (Python 3.11, 3.12 with Chromium, 3.13) and Postgres 17,
  `test_bundle_v1_fixture.py` unchanged.
