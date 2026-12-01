"""The agents view of a run: one box per agent, with roll-ups over its subtree.

Computed when read, from plain event columns plus a few small attributes of ``node``
spans (never the payloads), so no stored roll-up columns are needed: a 10,000-span run
takes tens of milliseconds on one machine (docs/design/agents-view.md).

What is an agent: a ``node`` span with ``agentflight.agent.name`` (or one whose
``agentflight.agent.name`` the server's redaction policy dropped). The hierarchy:

1. an agent's parent is the nearest agent above it in the span tree;
2. else the nearest agent at or above the span named by its
   ``agentflight.agent.launch_span_id`` (for senders that post agent nodes under the run's
   root span and link them to the step that launched them);
3. else the run itself (the ``main`` box).

Spans whose parent span isn't stored (yet) are grouped by that missing parent into a
``pending`` box under ``main`` (``running`` while the run is, then ``unknown``): an
integration may post an agent's node only when it finishes. Every span counts towards
exactly one box, so ``main``'s totals always equal the run's.

Linked child runs (``runs.parent_run_id``) are boxes of their own, under the box that
owns the span they were started from, with their stored totals; they are never added to
their parent's totals.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from agentflight import attributes as A
from agentflight import redaction
from agentflight.server.models import Event, Run
from agentflight.server.service import (
    _SPAN_ID,
    child_runs,
    count_child_runs,
    shown_status,
)

MAIN = "main"
SORTS = ("start", "tokens", "errors")
CHILD_RUNS_SHOWN = 50
_AGENT_FIELDS = {
    "name": A.AGENT_NAME,
    "task": A.AGENT_TASK,
    "model": A.AGENT_MODEL,
    "launch_span_id": A.AGENT_LAUNCH_SPAN_ID,
}
_EVENT_STATUS = {"ok": "ok", "error": "error", "unset": "unknown", "unknown": "unknown"}


class AgentsTooLarge(Exception):
    """The run has more spans than the agents view rolls up."""

    def __init__(self, spans: int, limit: int) -> None:
        self.spans = spans
        self.limit = limit
        super().__init__(
            f"run has {spans:,} spans; the server's agents view limit is {limit:,} spans "
            "per run (AGENTFLIGHT_MAX_AGENT_VIEW_SPANS)"
        )


@dataclass
class _Totals:
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int | None = None
    cache_write: int | None = None
    llm_calls: int = 0
    tool_calls: int = 0
    error_events: int = 0
    spans: int = 0
    failures: set[str] = field(default_factory=set)
    models: Counter[str] = field(default_factory=Counter)
    start: int | None = None
    end: int | None = None

    def add(self, other: _Totals) -> None:
        self.tokens_in += other.tokens_in
        self.tokens_out += other.tokens_out
        if other.cache_read is not None:
            self.cache_read = (self.cache_read or 0) + other.cache_read
        if other.cache_write is not None:
            self.cache_write = (self.cache_write or 0) + other.cache_write
        self.llm_calls += other.llm_calls
        self.tool_calls += other.tool_calls
        self.error_events += other.error_events
        self.spans += other.spans
        self.failures |= other.failures


def span_status(status: str | None, end_time_ns: int | None, run_status: str) -> str:
    """A box's status: the span's, or ``running`` / ``unknown`` while it hasn't ended."""
    if end_time_ns is None:
        return "running" if run_status == "running" else "unknown"
    return _EVENT_STATUS.get(status or "", "unknown")


def _tokens(t: _Totals) -> int:
    return t.tokens_in + t.tokens_out


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def _json_keys(raw: Any) -> set[str]:
    if raw is None:
        return set()
    try:
        doc = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return set()
    return set(doc) if isinstance(doc, dict) else set()


def _duration_ms(start: int | None, end: int | None) -> float | None:
    if start is None or end is None:
        return None
    return max(0, end - start) / 1e6


def new_input(
    tokens_in: int, cache_read: int | None, cache_write: int | None
) -> tuple[int | None, bool]:
    """(new, uncached input tokens, whether the sub-counts exceed ``tokens_in``). New input
    is None when no sub-count was reported, and never below 0."""
    if cache_read is None and cache_write is None:
        return None, False
    rest = tokens_in - (cache_read or 0) - (cache_write or 0)
    return max(rest, 0), rest < 0


def agents_view(
    session: Session,
    run_id: str,
    *,
    max_spans: int,
    all_nodes: bool = False,
    sort: str = "start",
    abandoned_before_ns: int | None = None,
) -> dict[str, Any] | None:
    """The agents view of a run as a JSON-ready dict; None if the run isn't stored.
    Raises :class:`AgentsTooLarge` above ``max_spans``."""
    run = session.get(Run, run_id)
    if run is None:
        return None
    if run.event_count > max_spans:
        raise AgentsTooLarge(run.event_count, max_spans)
    run_status = shown_status(run, abandoned_before_ns)

    rows = session.execute(
        select(
            Event.span_id,
            Event.parent_span_id,
            Event.kind,
            Event.name,
            Event.status,
            Event.status_message,
            Event.start_time_ns,
            Event.end_time_ns,
            Event.tokens_in,
            Event.tokens_out,
            Event.tokens_cache_read,
            Event.tokens_cache_write,
            Event.failure_id,
            Event.model,
        ).where(Event.run_id == run_id)
    ).all()
    node_rows = session.execute(
        select(
            Event.span_id,
            *(Event.attributes[key].as_string() for key in _AGENT_FIELDS.values()),
            Event.attributes[redaction.REDACTED].as_string(),
            Event.attributes[A.TRUNCATED].as_string(),
        ).where(Event.run_id == run_id, Event.kind == A.NODE)
    ).all()

    info: dict[str, Any] = {r.span_id: r for r in rows}
    parent_of: dict[str, str | None] = {r.span_id: r.parent_span_id for r in rows}

    # -- which node spans get a box --------------------------------------------------
    boxes: dict[str, dict[str, Any]] = {}
    plain_nodes = 0
    for span_id, name, task, model, launch, redacted_raw, truncated_raw in node_rows:
        redacted = _json_keys(redacted_raw)
        is_agent = name is not None or A.AGENT_NAME in redacted
        plain_nodes += not is_agent
        if not is_agent and not all_nodes:
            continue
        values = {"name": name, "task": task, "model": model, "launch_span_id": launch}
        boxes[span_id] = {
            "type": "agent" if is_agent else "node",
            "fields": {k: _text(v) for k, v in values.items()},
            "redacted": sorted(f for f, key in _AGENT_FIELDS.items() if key in redacted),
            "truncated": sorted(
                f for f, key in _AGENT_FIELDS.items() if key in _json_keys(truncated_raw)
            ),
        }

    # -- owner of every span: nearest box at or above it -------------------------------
    owner: dict[str, str] = {}

    def owner_of(span_id: str) -> str:
        path: list[str] = []
        current: str | None = span_id
        result = MAIN
        seen: set[str] = set()
        while current is not None:
            if current in owner:
                result = owner[current]
                break
            if current not in info:  # parent not stored (yet): a pending group
                result = f"pending:{current}"
                break
            if current in boxes:
                result = current
                break
            if current in seen:  # a parent cycle
                result = MAIN
                break
            seen.add(current)
            path.append(current)
            parent = parent_of[current]
            current = parent if parent != current else None
        for p in path:
            owner[p] = result
        return result

    def box_above(span_id: str) -> str:
        """Nearest box strictly above ``span_id`` (via its parent span)."""
        parent = parent_of.get(span_id)
        if parent is None or parent == span_id:
            return MAIN
        return owner_of(parent)

    # -- parent box of every agent / node box ------------------------------------------
    box_parent: dict[str, str] = {}
    launched_from: dict[str, dict[str, Any]] = {}
    for span_id, box in boxes.items():
        above = box_above(span_id)
        launch = box["fields"]["launch_span_id"]
        valid_launch = (
            launch is not None and _SPAN_ID.fullmatch(launch) is not None and launch in info
        )
        if valid_launch and launch != span_id:
            launched_from[span_id] = {"span_id": launch, "name": info[launch].name}
        if above != MAIN and not above.startswith("pending:"):
            box_parent[span_id] = above
            continue
        if valid_launch and launch != span_id:
            via_launch = owner_of(launch)
            if via_launch != span_id and not via_launch.startswith("pending:"):
                box_parent[span_id] = via_launch
                continue
        box_parent[span_id] = above
    # Break cycles (A launched from inside B, B from inside A): the box that closes a
    # loop goes under main.
    for start in list(box_parent):
        seen_chain: list[str] = []
        current = start
        while current in box_parent and current not in seen_chain:
            seen_chain.append(current)
            current = box_parent[current]
        if current in seen_chain:
            box_parent[seen_chain[-1]] = MAIN

    # -- totals ------------------------------------------------------------------------
    own: dict[str, _Totals] = {}
    pending_ids: set[str] = set()
    for r in rows:
        key = owner_of(r.span_id)
        if key.startswith("pending:"):
            pending_ids.add(key)
        t = own.setdefault(key, _Totals())
        t.spans += 1
        t.tokens_in += r.tokens_in or 0
        t.tokens_out += r.tokens_out or 0
        if r.tokens_cache_read is not None:
            t.cache_read = (t.cache_read or 0) + r.tokens_cache_read
        if r.tokens_cache_write is not None:
            t.cache_write = (t.cache_write or 0) + r.tokens_cache_write
        if r.kind == A.LLM:
            t.llm_calls += 1
            if r.model:
                t.models[r.model] += 1
        elif r.kind == A.TOOL:
            t.tool_calls += 1
        if r.status == "error":
            t.error_events += 1
            t.failures.add(r.failure_id or f"span:{r.span_id}")
        if r.start_time_ns is not None:
            t.start = r.start_time_ns if t.start is None else min(t.start, r.start_time_ns)
        end = r.end_time_ns
        if end is not None:
            t.end = end if t.end is None else max(t.end, end)
    # Agents whose parent span is missing sit in that pending group too.
    pending_ids.update(p for p in box_parent.values() if p.startswith("pending:"))
    for p in pending_ids:
        box_parent[p] = MAIN

    children: dict[str, list[str]] = {}
    for key, parent in box_parent.items():
        children.setdefault(parent, []).append(key)

    # Inclusive totals, children before parents (iterative: agents can nest deeply).
    inclusive: dict[str, _Totals] = {}
    visit: list[str] = []
    stack_keys = [MAIN]
    while stack_keys:
        key = stack_keys.pop()
        if key in inclusive:
            continue
        inclusive[key] = _Totals()
        visit.append(key)
        stack_keys.extend(children.get(key, []))
    for key in reversed(visit):
        inclusive[key].add(own.get(key, _Totals()))
        up = box_parent.get(key)
        if up is not None and key != MAIN:
            inclusive[up].add(inclusive[key])

    # Own totals: the box's spans and those of plain node boxes below it, without the
    # subtrees of its sub-agents (and of pending groups, which are agents waiting for their
    # node). With "show all nodes" off there are no node boxes, so this is just ``own``.
    agent_own: dict[str, _Totals] = {}
    for key in reversed(visit):
        mine = _Totals()
        mine.add(own.get(key, _Totals()))
        for kid in children.get(key, []):
            if boxes.get(kid, {}).get("type") == "node":
                mine.add(agent_own.get(kid, _Totals()))
        agent_own[key] = mine

    def total(key: str) -> _Totals:
        return inclusive.get(key) or _Totals()

    run_tokens = _tokens(total(MAIN))

    def share(tokens: int) -> float:
        return round(tokens / run_tokens, 4) if run_tokens else 0.0

    # -- linked child runs -------------------------------------------------------------
    child_count = count_child_runs(session, run_id)
    linked = child_runs(
        session, run_id, limit=CHILD_RUNS_SHOWN, abandoned_before_ns=abandoned_before_ns
    )

    # -- output ------------------------------------------------------------------------
    def counts(t: _Totals) -> dict[str, Any]:
        fresh, inconsistent = new_input(t.tokens_in, t.cache_read, t.cache_write)
        return {
            "tokens": _tokens(t),
            "tokens_in": t.tokens_in,
            "tokens_out": t.tokens_out,
            "tokens_cache_read": t.cache_read,
            "tokens_cache_write": t.cache_write,
            "tokens_new_input": fresh,
            "cache_counts_exceed_input": inconsistent,
            "llm_calls": t.llm_calls,
            "tool_calls": t.tool_calls,
            "errors": len(t.failures),
            "error_events": t.error_events,
            "span_count": t.spans,
        }

    def common(key: str, t: _Totals) -> dict[str, Any]:
        """Inclusive counts at the top level, own counts under ``own``, and both shares
        of the run's tokens (0-1)."""
        mine = agent_own.get(key, _Totals())
        return {
            **counts(t),
            "own": counts(mine),
            "share": share(_tokens(t)),
            "own_share": share(_tokens(mine)),
        }

    out: dict[str, dict[str, Any]] = {}
    main_t = total(MAIN)
    out[MAIN] = {
        "id": MAIN,
        "type": "root",
        "parent": None,
        "span_id": run.root_span_id,
        "run_id": run.id,
        "name": run.name,
        "task": None,
        "model": None,
        "model_inferred": False,
        "launch_span_id": None,
        "launched_from": None,
        "status": run_status,
        "status_message": info[run.root_span_id].status_message
        if run.root_span_id in info
        else None,
        "start_time_ns": run.start_time_ns,
        "end_time_ns": run.end_time_ns,
        "duration_ms": _duration_ms(run.start_time_ns, run.end_time_ns),
        **common(MAIN, main_t),
        "redacted": [],
        "truncated": [],
    }
    for key, box in boxes.items():
        r = info[key]
        t = total(key)
        model = box["fields"]["model"]
        inferred = False
        if model is None and own.get(key) and own[key].models:
            model = own[key].models.most_common(1)[0][0]
            inferred = True
        status = span_status(r.status, r.end_time_ns, run_status)
        out[key] = {
            "id": key,
            "type": box["type"],
            "parent": box_parent[key],
            "span_id": key,
            "run_id": run.id,
            "name": box["fields"]["name"] if box["type"] == "agent" else r.name,
            "node_name": r.name,
            "task": box["fields"]["task"],
            "model": model,
            "model_inferred": inferred,
            "launch_span_id": box["fields"]["launch_span_id"],
            "launched_from": launched_from.get(key),
            "status": status,
            "status_message": r.status_message,
            "start_time_ns": r.start_time_ns,
            "end_time_ns": r.end_time_ns,
            "duration_ms": _duration_ms(r.start_time_ns, r.end_time_ns),
            **common(key, t),
            "redacted": box["redacted"],
            "truncated": box["truncated"],
        }
    for key in pending_ids:
        t = total(key)
        mine = own.get(key, _Totals())
        missing = key.split(":", 1)[1]
        out[key] = {
            "id": key,
            "type": "pending",
            "parent": MAIN,
            "span_id": missing,
            "run_id": run.id,
            "name": None,
            "task": None,
            "model": mine.models.most_common(1)[0][0] if mine.models else None,
            "model_inferred": bool(mine.models),
            "launch_span_id": None,
            "launched_from": None,
            "status": "running" if run_status == "running" else "unknown",
            "status_message": None,
            "start_time_ns": mine.start,
            "end_time_ns": mine.end,
            "duration_ms": _duration_ms(mine.start, mine.end),
            **common(key, t),
            "redacted": [],
            "truncated": [],
        }
    for child in linked:
        anchor = MAIN
        if child.parent_span_id and child.parent_span_id in info:
            anchor = owner_of(child.parent_span_id)
        key = f"run:{child.id}"
        fresh, inconsistent = new_input(
            child.tokens_in, child.tokens_cache_read, child.tokens_cache_write
        )
        run_counts = {
            "tokens": child.tokens_in + child.tokens_out,
            "tokens_in": child.tokens_in,
            "tokens_out": child.tokens_out,
            "tokens_cache_read": child.tokens_cache_read,
            "tokens_cache_write": child.tokens_cache_write,
            "tokens_new_input": fresh,
            "cache_counts_exceed_input": inconsistent,
            "llm_calls": child.llm_calls,
            "tool_calls": child.tool_calls,
            "errors": child.errors,
            "error_events": child.error_events,
            "span_count": child.event_count,
        }
        out[key] = {
            "id": key,
            "type": "run",
            "parent": anchor,
            "span_id": child.root_span_id,
            "run_id": child.id,
            "parent_span_id": child.parent_span_id,
            "parent_source": child.parent_source,
            "name": child.name,
            "task": None,
            "model": None,
            "model_inferred": False,
            "launch_span_id": None,
            "launched_from": None,
            "status": child.status,
            "status_message": None,
            "start_time_ns": child.start_time_ns,
            "end_time_ns": child.end_time_ns,
            "duration_ms": child.duration_ms,
            # A linked run's totals are its own run's, not part of this run's: no share.
            **run_counts,
            "own": dict(run_counts),
            "share": None,
            "own_share": None,
            "redacted": [],
            "truncated": [],
        }
        children.setdefault(anchor, []).append(key)

    # -- tree order --------------------------------------------------------------------
    def sort_key(key: str) -> tuple[Any, ...]:
        box = out[key]
        start = box["start_time_ns"] if box["start_time_ns"] is not None else 2**63
        if sort == "tokens":  # own tokens, so a parent doesn't outrank its workers
            return (-box["own"]["tokens"], -box["tokens"], start, key)
        if sort == "errors":
            return (-box["errors"], -box["error_events"], start, key)
        return (start, key)

    ordered: list[dict[str, Any]] = []
    stack: list[tuple[str, int]] = [(MAIN, 0)]
    placed: set[str] = set()
    while stack:
        key, depth = stack.pop()
        if key in placed or key not in out:
            continue
        placed.add(key)
        box = out[key]
        box["depth"] = depth
        kids = sorted(children.get(key, []), key=sort_key)
        box["sub_agents"] = sum(1 for k in kids if out.get(k, {}).get("type") in ("agent",))
        ordered.append(box)
        stack.extend((k, depth + 1) for k in reversed(kids))

    agent_count = sum(1 for b in ordered if b["type"] == "agent")
    return {
        "run_id": run.id,
        "run_name": run.name,
        "status": run_status,
        "span_count": run.event_count,
        "agent_count": agent_count,
        "pending_count": len(pending_ids),
        "node_count": sum(1 for b in ordered if b["type"] == "node"),
        "plain_node_count": plain_nodes,
        "child_run_count": child_count,
        "child_runs_shown": len(linked),
        "all_nodes": all_nodes,
        "sort": sort,
        "agents": ordered,
    }


def highlights(view: dict[str, Any]) -> dict[str, Any]:
    """What the summary bar shows: failed boxes, and the box with the most **own** tokens
    (its spans without its sub-agents', so a parent doesn't outrank its workers) with its
    own share of the run; plus each box's own and inclusive share (0-1000, for the bars)."""
    boxes = view["agents"]
    candidates = [b for b in boxes if b["type"] in ("root", "agent", "pending", "node")]
    failed = [b for b in boxes if b["type"] != "root" and b["status"] == "error"]
    top = max(candidates, key=lambda b: (b["own"]["tokens"], b["type"] != "root"), default=None)
    if top is not None and top["own"]["tokens"] == 0:
        top = None

    def bar(value: float | None) -> int:
        return min(1000, round(1000 * value)) if value else 0

    return {
        "failed": failed,
        "top": top,
        "top_share_pct": round(100 * top["own_share"]) if top is not None else None,
        "share": {b["id"]: bar(b["share"]) for b in boxes},
        "own_share": {b["id"]: bar(b["own_share"]) for b in boxes},
        "running": [b for b in boxes if b["type"] != "root" and b["status"] == "running"],
    }


def box_for_span(
    session: Session,
    run_id: str,
    span_id: str,
    *,
    max_spans: int,
    abandoned_before_ns: int | None = None,
) -> dict[str, Any] | None:
    """The agents-view box of ``span_id`` (an agent, a plain node or a pending group's
    missing parent), as the Agents tab shows it; None if it isn't a box or the run is
    over the cap."""
    try:
        view = agents_view(
            session,
            run_id,
            max_spans=max_spans,
            all_nodes=True,
            abandoned_before_ns=abandoned_before_ns,
        )
    except AgentsTooLarge:
        return None
    if view is None:
        return None
    boxes: list[dict[str, Any]] = view["agents"]
    for box in boxes:
        if box["type"] in ("agent", "node", "pending") and box["span_id"] == span_id:
            return box
    return None
