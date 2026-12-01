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
warm-ups each. Measured on the code with own totals (`own`, `own_share`), which the
first measurement of the day didn't have.

| Spans (stored characters) | | SQLite | Postgres 17 |
| --- | --- | --- | --- |
| 10,000 (16.6 M) | agents view | 64.6 / 66.7 / 109.1 | 45.3 / 49.0 / 90.5 |
| | with "show all nodes" | 71.4 / 77.4 / 110.7 | 56.0 / 64.9 / 110.5 |
| | *reference:* `span_tree_order` (the run page) | 22.1 / 24.8 / 61.3 | 15.6 / 16.2 / 56.5 |
| 50,000 (82.8 M) | agents view | 339.5 / 350.7 / 433.7 | 282.5 / 309.7 / 336.8 |
| | with "show all nodes" | 398.9 / 468.5 / 476.4 | 335.3 / 403.0 / 414.6 |
| | *reference:* `span_tree_order` | 130.6 / 194.1 / 206.4 | 104.6 / 170.3 / 175.3 |

Roughly linear in spans. 50,000 is the default `AGENTFLIGHT_MAX_AGENT_VIEW_SPANS`;
above it the API answers `413` and the page explains why.
