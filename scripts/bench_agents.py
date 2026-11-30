"""Time the agents view (``GET /v1/runs/{id}/agents``) on one large run.

Builds one run of ``--spans`` spans through the server's ingest path
(``service.ingest_spans``): ``--agents`` agents (one nested under another), each with
nodes, LLM calls (with cached-token sub-counts) and tool calls carrying realistic
payloads, a failing agent, and two linked child runs. Then times
``agents.agents_view`` (what the API and the page call) ``--repeats`` times after
``--warmup`` warm-ups, with ``service.span_tree_order`` (what the run page already pays)
as a reference, and checks that the ``main`` box's totals equal the stored run totals.

Numbers are from one machine; rerun on yours.

    python scripts/bench_agents.py --url sqlite:////tmp/agents.db --json out.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import statistics
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agentflight import attributes as A  # noqa: E402

RUN_ID = "a9" * 16
CHILD_IDS = ("c1" * 16, "c2" * 16)
FILLER = "the quick brown fox jumps over the lazy dog "


def _text(n: int) -> str:
    return (FILLER * (n // len(FILLER) + 1))[:n]


class _Spans:
    def __init__(self, trace: str) -> None:
        from agentflight.server.schemas import SpanIn

        self.SpanIn = SpanIn
        self.trace = trace
        self.items: list[Any] = []
        self.n = 0
        self.clock = 1_700_000_000_000_000_000

    def add(self, parent: str | None, name: str, attrs: dict[str, Any], status: str = "ok") -> str:
        self.n += 1
        self.clock += 1_000_000
        sid = f"{self.trace[:4]}{self.n:012x}"
        self.items.append(
            self.SpanIn(
                trace_id=self.trace,
                span_id=sid,
                parent_span_id=parent,
                name=name,
                start_time_ns=self.clock,
                end_time_ns=self.clock + 500_000,
                status=status,
                status_message="boom" if status == "error" else None,
                attributes=attrs,
            )
        )
        return sid


def build(spans: int, agents: int, rng: random.Random) -> tuple[list[Any], list[Any]]:
    run = _Spans(RUN_ID)
    root = run.add(None, "run:bench", {A.KIND: A.RUN, A.RUN_NAME: "bench"})
    per_agent = (spans - 1 - agents) // agents
    agent_ids: list[str] = []
    for a in range(agents):
        parent = agent_ids[0] if a == 1 else root  # agent 1 is nested under agent 0
        aid = run.add(
            parent,
            f"agent:worker-{a}",
            {
                A.KIND: A.NODE,
                A.NODE_NAME: f"worker-{a}",
                A.AGENT_NAME: f"worker-{a}",
                A.AGENT_TASK: f"task {a}",
                A.NODE_INPUT: json.dumps(_text(2000)),
            },
        )
        agent_ids.append(aid)
        step = aid
        for i in range(per_agent):
            roll = rng.random()
            if i % 20 == 0:
                step = run.add(aid, "step", {A.KIND: A.NODE, A.NODE_NAME: "step"})
            elif roll < 0.33:
                ti = rng.randint(1_000, 60_000)
                run.add(
                    step,
                    "llm:claude",
                    {
                        A.KIND: A.LLM,
                        A.LLM_MODEL: "claude-sonnet-4",
                        A.LLM_TOKENS_IN: ti,
                        A.LLM_TOKENS_OUT: rng.randint(50, 1_500),
                        A.LLM_CACHE_READ_TOKENS: int(ti * 0.85),
                        A.LLM_CACHE_WRITE_TOKENS: int(ti * 0.05),
                        A.LLM_MESSAGES: json.dumps([{"role": "user", "content": _text(1500)}]),
                        A.LLM_RESPONSE: json.dumps(_text(400)),
                    },
                )
            else:
                failed = a == agents - 1 and i % 50 == 1
                run.add(
                    step,
                    "tool:Bash",
                    {
                        A.KIND: A.TOOL,
                        A.TOOL_NAME: "Bash",
                        A.TOOL_ARGS: json.dumps({"cmd": _text(150)}),
                        A.TOOL_RESULT: json.dumps(_text(1200)),
                    },
                    status="error" if failed else "ok",
                )
    while run.n < spans:
        run.add(root, "tool:Read", {A.KIND: A.TOOL, A.TOOL_NAME: "Read"})
    children: list[Any] = []
    for cid in CHILD_IDS:
        child = _Spans(cid)
        croot = child.add(
            None,
            "run:child",
            {
                A.KIND: A.RUN,
                A.RUN_NAME: "child",
                A.RUN_PARENT_RUN_ID: RUN_ID,
                A.RUN_PARENT_SPAN_ID: agent_ids[2],
            },
        )
        for _ in range(299):
            child.add(croot, "tool:Read", {A.KIND: A.TOOL, A.TOOL_NAME: "Read"})
        children.extend(child.items)
    return run.items, children


def timed(fn: Callable[[], Any], repeats: int, warmup: int) -> dict[str, float]:
    for _ in range(warmup):
        fn()
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    ordered = sorted(samples)
    return {
        "median_ms": round(statistics.median(ordered), 1),
        "p95_ms": round(ordered[int(0.95 * (len(ordered) - 1))], 1),
        "max_ms": round(ordered[-1], 1),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--spans", type=int, default=10_000)
    parser.add_argument("--agents", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=25)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()

    from sqlalchemy.orm import Session

    from agentflight.server import agents, service
    from agentflight.server.db import make_engine
    from agentflight.server.models import Base, Run

    engine = make_engine(args.url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    run_spans, child_spans = build(args.spans, args.agents, random.Random(5))
    started = time.perf_counter()
    for batch in (run_spans, child_spans):
        for i in range(0, len(batch), 500):
            with Session(engine) as session:
                service.ingest_spans(session, batch[i : i + 500])
    ingest_s = time.perf_counter() - started

    with Session(engine) as session:
        cap = args.spans + 1

        def view(all_nodes: bool = False) -> dict[str, Any]:
            out = agents.agents_view(session, RUN_ID, max_spans=cap, all_nodes=all_nodes)
            assert out is not None
            return out

        result = view()
        run = session.get(Run, RUN_ID)
        assert run is not None
        main_box = result["agents"][0]
        checks = {
            "tokens_in": (main_box["tokens_in"], run.tokens_in),
            "tokens_cache_read": (main_box["tokens_cache_read"], run.tokens_cache_read),
            "llm_calls": (main_box["llm_calls"], run.llm_calls),
            "tool_calls": (main_box["tool_calls"], run.tool_calls),
            "errors": (main_box["errors"], run.errors),
        }
        for key, (got, stored) in checks.items():
            assert got == stored, (key, got, stored)
        timings = {
            "agents_view": timed(view, args.repeats, args.warmup),
            "agents_view_all_nodes": timed(lambda: view(True), args.repeats, args.warmup),
            "span_tree_order_reference": timed(
                lambda: service.span_tree_order(session, RUN_ID), args.repeats, args.warmup
            ),
        }
        chars = service.stored_chars(session, RUN_ID)

    import sqlalchemy

    out = {
        "dialect": engine.dialect.name,
        "server_version": ".".join(str(v) for v in (engine.dialect.server_version_info or ())),
        "spans": result["span_count"],
        "agents": result["agent_count"],
        "child_runs": result["child_run_count"],
        "stored_chars": chars,
        "main_equals_run_totals": {k: v[0] for k, v in checks.items()},
        "ingest_s": round(ingest_s, 1),
        "repeats": args.repeats,
        "warmup": args.warmup,
        **timings,
        "python": platform.python_version(),
        "sqlalchemy": sqlalchemy.__version__,
        "machine": f"{platform.machine()}, {os.cpu_count()} CPUs",
    }
    Base.metadata.drop_all(engine)
    engine.dispose()
    if engine.dialect.name == "sqlite" and "///" in args.url:
        path = args.url.split("///", 1)[1]
        for suffix in ("", "-wal", "-shm"):
            Path(f"{path}{suffix}").unlink(missing_ok=True)
    print(json.dumps(out, indent=1))
    if args.json:
        args.json.write_text(json.dumps(out, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
