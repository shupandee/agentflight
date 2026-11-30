# Agents view read time (2026-11-30, one machine)

`scripts/bench_agents.py` (method in its docstring) ingests one run through
`service.ingest_spans`: 10 agents (one nested under another), each with step nodes, LLM
calls (1.5k-character messages, cached-token sub-counts) and tool calls (1.2k-character
results), one failing agent, and two linked child runs of 300 spans. It times
`agents.agents_view` (what `GET /v1/runs/{id}/agents` and `/ui/runs/{id}/agents` call)
and checks that the `main` box's totals equal the stored run totals (they did, every
run). Raw numbers: `agents-view-2026-11-30.json`.

- Machine: Linux x86_64, Intel(R) Xeon(R) Processor, 8 CPUs, 15 GiB RAM
- Python: CPython 3.13.5, SQLAlchemy 2.1.9; SQLite 3.46.1 (file, WAL), PostgreSQL 17.12

Median / p95 / max in ms; 10,000 spans: 25 repeats, 50,000 spans: 10 repeats, after 3
warm-ups each.

| Spans (stored characters) | | SQLite | Postgres 17 |
| --- | --- | --- | --- |
| 10,000 (16.6 M) | agents view | 58.5 / 61.6 / 97.2 | 45.9 / 50.0 / 92.5 |
| | with "show all nodes" | 64.9 / 67.8 / 100.6 | 51.2 / 76.0 / 96.6 |
| | *reference:* `span_tree_order` (the run page) | 21.8 / 27.1 / 58.9 | 15.4 / 48.8 / 71.6 |
| 50,000 (82.8 M) | agents view | 327.2 / 354.4 / 390.0 | 241.9 / 264.4 / 336.0 |
| | with "show all nodes" | 354.0 / 411.1 / 455.5 | 291.1 / 364.8 / 367.1 |
| | *reference:* `span_tree_order` | 129.4 / 184.8 / 195.3 | 104.0 / 177.5 / 180.8 |

Roughly linear in spans. 50,000 is the default `AGENTFLIGHT_MAX_AGENT_VIEW_SPANS`;
above it the API answers `413` and the page explains why.
