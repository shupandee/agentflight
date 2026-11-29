"""Compare two recorded runs: which spans match, and what changed between them.

Pure Python with no SDK or server imports, so the server, the viewer and a client-side
CLI can share it, and it works offline on saved runs::

    result = agentflight.diff_runs(base_run, head_run)  # two GET /v1/runs/{id} documents
    result.status  # "same", "different" or "not_comparable"

How spans are matched (see ``docs/design/run-diff-export.md``):

1. When one run is a replay or fork of the other (``agentflight.replay.source_run``), model
   and tool steps are paired by step index (``agentflight.replay.step``).
2. Everything else is matched top-down through the span tree. Among the children of two
   matched spans: (a) same match key and identical input, then (b) same match key by
   occurrence among the remaining siblings, then (c) an LCS over the remaining kinds.

Redacted values are never reported as equal: the originals aren't stored, so two equal
markers may hide different values. They are ``unknown``, and only the redaction metadata
(rule names, counts) is compared. Truncated values that agree are ``unknown`` too.

Limits are checked before any work: ``DiffTooLarge`` is raised when either run has more
spans than ``max_spans`` or more characters of stored payload than ``max_chars``. Strings
longer than ``max_difflib_chars`` are never handed to ``difflib``, nor is anything once one
diff has handed it ``max_difflib_total_chars`` in all; such values are still compared and
reported ``changed``, just without a text diff.

Timing and usage (tokens, cost) are reported but never make a pair or run different.
"""

from __future__ import annotations

import contextvars
import difflib
import json
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from dataclasses import field as _field
from typing import Any, Literal

from agentflight import attributes as A
from agentflight.steps import STEP_KINDS, steps

# Defaults chosen from the one-machine benchmark in docs/benchmarks/diff-caps-2026-11-29.md
DEFAULT_MAX_SPANS = 10_000
DEFAULT_MAX_CHARS = 64 * 1024 * 1024  # characters of stored payload per run
DEFAULT_MAX_DIFFLIB_CHARS = 200_000
DEFAULT_MAX_DIFFLIB_TOTAL_CHARS = 2_000_000
# Output caps per value: presentation picks (not benchmarked), adjustable in DiffOptions
DEFAULT_MAX_DIFF_LINES = 200
DEFAULT_MAX_PATHS = 50

REDACTED_ATTR = "agentflight.redacted"  # same key as agentflight.redaction.REDACTED

PairStatus = Literal["same", "changed", "added", "removed", "unknown"]
ChangeStatus = Literal["changed", "unknown"]
# "same_run": base and head are the same stored run (see :func:`same_run`)
Pairing = Literal["replay", "fork", "generic", "same_run"]

# Payload fields compared per kind: (inputs, outputs). Inputs also drive pass (a).
INPUT_KEYS: dict[str, tuple[str, ...]] = {
    A.LLM: (A.LLM_MESSAGES, A.LLM_PARAMS),
    A.TOOL: (A.TOOL_ARGS,),
    A.NODE: (A.NODE_INPUT,),
}
OUTPUT_KEYS: dict[str, tuple[str, ...]] = {
    A.LLM: (A.LLM_RESPONSE,),
    A.TOOL: (A.TOOL_RESULT,),
    A.NODE: (A.NODE_OUTPUT,),
    A.DECISION: (A.DECISION_CHOICE, A.DECISION_REASON),
    A.STATE: (A.STATE_OLD, A.STATE_NEW),
}
# Compared as their own fields, not as "other attributes".
_FIELD_KEYS = frozenset(
    {
        A.KIND,
        A.LLM_MODEL,
        A.LLM_TOKENS_IN,
        A.LLM_TOKENS_OUT,
        A.LLM_COST_USD,
        A.ERROR_TYPE,
        A.ERROR_MESSAGE,
        A.FAILURE_ID,
        A.RUN_METADATA,
    }
    | {k for keys in INPUT_KEYS.values() for k in keys}
    | {k for keys in OUTPUT_KEYS.values() for k in keys}
)
# Differ between any two runs by design; never reported as attribute changes.
_VOLATILE_PREFIXES = ("agentflight.replay.", "agentflight.import.", "otel.")
_VOLATILE_KEYS = frozenset({A.TRUNCATED, REDACTED_ATTR, A.RUN_DROPPED_SPANS})
_USAGE_FIELDS = (
    ("tokens_in", A.LLM_TOKENS_IN),
    ("tokens_out", A.LLM_TOKENS_OUT),
    ("cost_usd", A.LLM_COST_USD),
)
# Run fields compared at run level; duration is reported, never a difference by itself.
_RUN_FIELDS = (
    "status",
    "event_count",
    "llm_calls",
    "tool_calls",
    "errors",
    "error_events",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "dropped_spans",
)


class DiffTooLarge(ValueError):
    """A run is over a diff limit (span count or stored characters); nothing was compared."""


@dataclass(frozen=True)
class DiffOptions:
    max_spans: int = DEFAULT_MAX_SPANS
    max_chars: int = DEFAULT_MAX_CHARS  # characters of stored payload per run
    max_difflib_chars: int = DEFAULT_MAX_DIFFLIB_CHARS  # per string, checked on input
    # all strings one diff hands to difflib; text diffs past it are skipped (and flagged)
    max_difflib_total_chars: int = DEFAULT_MAX_DIFFLIB_TOTAL_CHARS
    # Presentation picks, not benchmarked: text-diff lines and JSON paths kept per value
    max_diff_lines: int = DEFAULT_MAX_DIFF_LINES
    max_paths: int = DEFAULT_MAX_PATHS
    payload_diffs: bool = True  # False: statuses and JSON paths only, no text diffs


@dataclass
class Change:
    """One compared field of a matched pair that didn't come out ``same``."""

    field: str
    status: ChangeStatus
    # Why: "differs", "added", "removed", "redaction differs", "redacted on base|head|both",
    # "truncated on base|head|both"
    reason: str
    # Stored values; omitted (None) when either side is redacted, so a plain value is
    # never shown next to a marker as if it were the redacted original.
    base: Any = None
    head: Any = None
    paths: list[str] = _field(default_factory=list)  # JSON paths that differ
    paths_truncated: bool = False
    text_diff: list[str] | None = None  # unified diff lines of a differing string
    text_diff_truncated: bool = False
    too_large_for_text_diff: bool = False
    # attribute redaction info per side ({rules, count, ...}), when either side is redacted
    redaction: dict[str, Any] | None = None


@dataclass
class Pair:
    """A span of ``base`` matched with a span of ``head``, or one with no counterpart."""

    base_span_id: str | None
    head_span_id: str | None
    kind: str
    name: str
    status: PairStatus
    # How it was matched: "root", "replay_step", "input", "occurrence", "lcs"; None when
    # unmatched (added/removed)
    match: str | None
    depth: int = 0
    changes: list[Change] = _field(default_factory=list)
    # Informational, never a difference by itself: token and cost values that differ,
    # as field -> {"base", "head", "delta"?}
    usage: dict[str, dict[str, Any]] = _field(default_factory=dict)
    # Timing never makes a pair "changed": (head - base) in ms, None when unknown
    duration_delta_ms: float | None = None
    start_offset_delta_ms: float | None = None
    # For replay/fork pairs: step index, and the replaying side's source
    replay_step: int | None = None
    replay_source: str | None = None
    # Unmatched spans: how many spans the subtree holds (this one included)
    subtree_size: int = 1


@dataclass
class RunDiff:
    base_id: str
    head_id: str
    pairing: Pairing
    # field -> {"base", "head", "delta"?}: run fields that differ (each one a difference)
    run: dict[str, dict[str, Any]]
    run_changes: list[Change]
    pairs: list[Pair]
    warnings: list[str]
    # Same shape as ``run``, never a difference by itself: duration and the run's token
    # and cost totals
    info: dict[str, dict[str, Any]] = _field(default_factory=dict)
    # Sides whose run hadn't finished when compared: side -> "running" or "abandoned".
    # Spans may still arrive (running), or the run never ended (abandoned); either way
    # the result describes the run so far. Each one is also in ``warnings``.
    unfinished: dict[str, str] = _field(default_factory=dict)

    def counts(self) -> dict[str, int]:
        out = {s: 0 for s in ("same", "changed", "added", "removed", "unknown")}
        for p in self.pairs:
            out[p.status] += 1
        return out

    @property
    def status(self) -> Literal["same", "different", "not_comparable"]:
        """``different`` if anything comparable differs; ``not_comparable`` if nothing
        differs but some values couldn't be compared (redacted or truncated)."""
        if self.run or any(c.status == "changed" for c in self.run_changes):
            return "different"
        if any(p.status in ("changed", "added", "removed") for p in self.pairs):
            return "different"
        if any(c.status == "unknown" for c in self.run_changes) or any(
            p.status == "unknown" for p in self.pairs
        ):
            return "not_comparable"
        return "same"

    def exit_code(self, *, strict: bool = False) -> int:
        """0 same, 1 differences, 3 nothing differs but some values not comparable
        (1 with ``strict``). 2 is left for errors."""
        status = self.status
        if status == "same":
            return 0
        if status == "different":
            return 1
        return 1 if strict else 3

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["status"] = self.status
        out["counts"] = self.counts()
        return out


# --- inputs -----------------------------------------------------------------------------


def _loads(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_loads(value), sort_keys=True, ensure_ascii=False, default=str)


def _info_map(event: Mapping[str, Any], name: str, attr: str) -> dict[str, Any]:
    value = event.get(name)
    if not isinstance(value, dict) or not value:
        value = _loads((event.get("attributes") or {}).get(attr))
    return value if isinstance(value, dict) else {}


def _value_size(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return 8
    return len(json.dumps(value, ensure_ascii=False, default=str))


def stored_size(run: Mapping[str, Any]) -> int:
    """Characters of stored payload a run document holds: attribute values, span events
    and status messages (the same measure the server sums before loading a run)."""
    total = 0
    for event in run.get("events") or []:
        for value in (event.get("attributes") or {}).values():
            total += _value_size(value)
        if event.get("span_events"):
            total += _value_size(event["span_events"])
        total += len(event.get("status_message") or "")
    return total


def check_limits(run: Mapping[str, Any], options: DiffOptions, side: str) -> None:
    events = run.get("events") or []
    count = max(len(events), int(run.get("event_count") or 0))
    if count > options.max_spans:
        raise DiffTooLarge(f"{side} run has {count} spans; the diff limit is {options.max_spans}")
    size = stored_size(run)
    if size > options.max_chars:
        raise DiffTooLarge(
            f"{side} run holds {size} characters of stored payload; the diff limit is "
            f"{options.max_chars}"
        )


@dataclass
class _Span:
    id: str
    parent: str | None
    kind: str
    name: str
    start: int
    end: int | None
    status: str
    status_message: str | None
    attrs: dict[str, Any]
    span_events: list[dict[str, Any]]
    redacted: dict[str, Any]
    truncated: dict[str, Any]


class _Tree:
    """A run's spans as a tree. Spans whose parent isn't in the run, and spans in a parent
    cycle, hang under the virtual root (``None``), as in the viewer's tree order."""

    def __init__(self, run: Mapping[str, Any]) -> None:
        self.run = run
        self.spans: dict[str, _Span] = {}
        for e in run.get("events") or []:
            sid = str(e.get("span_id"))
            self.spans[sid] = _Span(
                id=sid,
                parent=e.get("parent_span_id"),
                kind=str(e.get("kind") or "span"),
                name=str(e.get("name") or ""),
                start=int(e.get("start_time_ns") or 0),
                end=e.get("end_time_ns"),
                status=str(e.get("status") or "unset"),
                status_message=e.get("status_message"),
                attrs=dict(e.get("attributes") or {}),
                span_events=list(e.get("span_events") or []),
                redacted=_info_map(e, "redacted", REDACTED_ATTR),
                truncated=_info_map(e, "truncated", A.TRUNCATED),
            )
        ordered = sorted(self.spans.values(), key=lambda s: (s.start, s.end or 0, s.id))
        self.children: dict[str | None, list[str]] = {}
        for s in ordered:
            key = s.parent if s.parent in self.spans and s.parent != s.id else None
            self.children.setdefault(key, []).append(s.id)
        reachable: set[str] = set()
        stack = list(self.children.get(None, []))
        while stack:
            sid = stack.pop()
            if sid in reachable:
                continue
            reachable.add(sid)
            stack.extend(self.children.get(sid, []))
        stuck = [s.id for s in ordered if s.id not in reachable]
        for sid in stuck:  # parent cycles: break them at the virtual root
            parent = self.spans[sid].parent
            if parent in self.children and sid in self.children[parent]:
                self.children[parent].remove(sid)
        if stuck:
            roots = self.children.setdefault(None, [])
            roots.extend(sid for sid in stuck if sid not in roots)
            roots.sort(key=lambda sid: (self.spans[sid].start, self.spans[sid].id))
        self.run_start = run.get("start_time_ns")
        if self.run_start is None and ordered:
            self.run_start = ordered[0].start
        self.root = self._root()

    def _root(self) -> _Span | None:
        root_id = self.run.get("root_span_id")
        if root_id in self.spans:
            return self.spans[root_id]
        for s in self.spans.values():
            if s.attrs.get(A.KIND) == A.RUN:
                return s
        return None

    def subtree_size(self, sid: str) -> int:
        count, stack, seen = 0, [sid], set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            count += 1
            stack.extend(self.children.get(cur, []))
        return count


def match_key(span: _Span) -> str:
    """What a span is matched on. LLM spans aren't keyed on their name or model: the
    default name ``llm:<model>`` changes with the model, which is compared instead."""
    a = span.attrs
    if span.kind == A.RUN:
        return "run"
    if span.kind == A.LLM:
        return "llm"
    if span.kind == A.TOOL and A.TOOL_NAME in a:
        return f"tool:{a[A.TOOL_NAME]}"
    if span.kind == A.NODE and A.NODE_NAME in a:
        return f"node:{a[A.NODE_NAME]}"
    if span.kind == A.DECISION and A.DECISION_NAME in a:
        return f"decision:{a[A.DECISION_NAME]}"
    if span.kind == A.STATE and A.STATE_KEY in a:
        return f"state:{a[A.STATE_KEY]}"
    return f"{span.kind}:{span.name}"


def input_fingerprint(span: _Span) -> str | None:
    """Canonical input of a span, or None when it has none that can be shown identical
    (no input fields, or an input that is redacted or truncated)."""
    keys = INPUT_KEYS.get(span.kind)
    if not keys or not any(k in span.attrs for k in keys):
        return None
    if any(k in span.redacted or k in span.truncated for k in keys):
        return None
    return json.dumps(
        {k: _canonical(span.attrs[k]) for k in keys if k in span.attrs}, sort_keys=True
    )


# --- matching ---------------------------------------------------------------------------


def _lcs_pairs(a: Sequence[str], b: Sequence[str]) -> list[tuple[int, int]]:
    n, m = len(a), len(b)
    if n * m > 4_000_000:  # quadratic table; leave the rest unmatched instead
        return []
    table = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        for j in range(m - 1, -1, -1):
            table[i][j] = (
                table[i + 1][j + 1] + 1 if a[i] == b[j] else max(table[i + 1][j], table[i][j + 1])
            )
    out, i, j = [], 0, 0
    while i < n and j < m:
        if a[i] == b[j]:
            out.append((i, j))
            i, j = i + 1, j + 1
        elif table[i + 1][j] >= table[i][j + 1]:
            i += 1
        else:
            j += 1
    return out


def match_siblings(
    base: _Tree, head: _Tree, base_ids: Sequence[str], head_ids: Sequence[str]
) -> list[tuple[str, str, str]]:
    """Pair two sibling lists (in start order): (base id, head id, how)."""
    pairs: list[tuple[str, str, str]] = []
    used_b: set[str] = set()
    used_h: set[str] = set()
    bkeys = {b: match_key(base.spans[b]) for b in base_ids}
    hkeys = {h: match_key(head.spans[h]) for h in head_ids}

    # (a) same key and identical canonical input
    hfp = {h: input_fingerprint(head.spans[h]) for h in head_ids}
    for b in base_ids:
        fp = input_fingerprint(base.spans[b])
        if fp is None:
            continue
        for h in head_ids:
            if h not in used_h and hkeys[h] == bkeys[b] and hfp[h] == fp:
                pairs.append((b, h, "input"))
                used_b.add(b)
                used_h.add(h)
                break

    # (b) same key, by occurrence among the remaining same-key siblings
    rest_h: dict[str, list[str]] = {}
    for h in head_ids:
        if h not in used_h:
            rest_h.setdefault(hkeys[h], []).append(h)
    for b in base_ids:
        if b in used_b:
            continue
        queue = rest_h.get(bkeys[b])
        if queue:
            h = queue.pop(0)
            pairs.append((b, h, "occurrence"))
            used_b.add(b)
            used_h.add(h)

    # (c) LCS over the kinds of what is left
    left_b = [b for b in base_ids if b not in used_b]
    left_h = [h for h in head_ids if h not in used_h]
    for i, j in _lcs_pairs(
        [base.spans[b].kind for b in left_b], [head.spans[h].kind for h in left_h]
    ):
        pairs.append((left_b[i], left_h[j], "lcs"))
    return pairs


def _replay_pairs(source: _Tree, replay: _Tree) -> dict[str, tuple[str, int, str | None]]:
    """source span id -> (replay span id, step index, replay source) by step index."""
    recorded = steps(list(source.run.get("events") or []))
    by_index: dict[int, _Span] = {}
    for s in replay.spans.values():
        step = s.attrs.get(A.REPLAY_STEP)
        if s.kind in STEP_KINDS and isinstance(step, int) and not isinstance(step, bool):
            by_index.setdefault(step, s)
    out: dict[str, tuple[str, int, str | None]] = {}
    for st in recorded:
        other = by_index.get(st.index)
        if other is not None and st.span_id in source.spans:
            src = other.attrs.get(A.REPLAY_SOURCE)
            out[st.span_id] = (other.id, st.index, str(src) if src is not None else None)
    return out


# --- comparing values -------------------------------------------------------------------


def _json_paths(a: Any, b: Any, path: str, out: list[tuple[str, Any, Any]], cap: int) -> None:
    if len(out) > cap:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            sub = f"{path}.{k}" if str(k).isidentifier() else f"{path}[{json.dumps(str(k))}]"
            if k not in a or k not in b:
                out.append((sub, a.get(k), b.get(k)))
            else:
                _json_paths(a[k], b[k], sub, out, cap)
        return
    if isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            sub = f"{path}[{i}]"
            if i >= len(a) or i >= len(b):
                out.append((sub, a[i] if i < len(a) else None, b[i] if i < len(b) else None))
            else:
                _json_paths(a[i], b[i], sub, out, cap)
        return
    if _canonical(a) != _canonical(b):
        out.append((path, a, b))


# Characters left for difflib in the current diff_runs call (None: no budget).
_difflib_left: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "agentflight_difflib_left", default=None
)


def _text_diff(change: Change, a: str, b: str, options: DiffOptions) -> None:
    if not options.payload_diffs:
        return
    if len(a) > options.max_difflib_chars or len(b) > options.max_difflib_chars:
        change.too_large_for_text_diff = True  # checked on input: difflib never sees it
        return
    left = _difflib_left.get()
    if left is not None:
        if len(a) + len(b) > left:
            change.too_large_for_text_diff = True  # this diff's difflib budget is spent
            return
        _difflib_left.set(left - len(a) - len(b))
    lines = list(
        difflib.unified_diff(a.splitlines(), b.splitlines(), "base", "head", lineterm="", n=2)
    )[2:]  # drop the ---/+++ header
    if len(lines) > options.max_diff_lines:
        lines = lines[: options.max_diff_lines]
        change.text_diff_truncated = True
    change.text_diff = lines


def compare_value(
    label: str,
    base: tuple[bool, Any, dict[str, Any] | None, bool],
    head: tuple[bool, Any, dict[str, Any] | None, bool],
    options: DiffOptions,
) -> Change | None:
    """Compare one stored value. Each side is (present, value, redaction info or None,
    truncated). Returns None when the values are the same."""
    b_present, b_val, b_red, b_trunc = base
    h_present, h_val, h_red, h_trunc = head
    if b_red is not None or h_red is not None:
        info = {"base": b_red, "head": h_red}
        if b_red is None or h_red is None:
            side = "base" if b_red is not None else "head"
            return Change(label, "unknown", f"redacted on {side}", redaction=info)
        if _canonical(b_val) != _canonical(h_val):
            # Where they differ (paths only: no values next to markers)
            change = Change(label, "changed", "differs outside redacted parts", redaction=info)
            where: list[tuple[str, Any, Any]] = []
            _json_paths(_loads(b_val), _loads(h_val), "$", where, options.max_paths)
            change.paths_truncated = len(where) > options.max_paths
            change.paths = [p for p, _, _ in where[: options.max_paths]]
            return change
        if (sorted(map(str, b_red.get("rules", []))), b_red.get("count")) != (
            sorted(map(str, h_red.get("rules", []))),
            h_red.get("count"),
        ) or bool(b_red.get("dropped")) != bool(h_red.get("dropped")):
            return Change(label, "changed", "redaction differs", redaction=info)
        return Change(label, "unknown", "redacted on both", redaction=info)
    if b_present != h_present:
        reason = "added" if h_present else "removed"
        return Change(label, "changed", reason, base=b_val, head=h_val)
    if not b_present:
        return None
    if b_trunc or h_trunc:
        if b_trunc and h_trunc and isinstance(b_val, str) and isinstance(h_val, str):
            if b_val == h_val:
                return Change(label, "unknown", "truncated on both")
            change = Change(label, "changed", "differs", base=b_val, head=h_val)
            _text_diff(change, b_val, h_val, options)
            return change
        side = "both" if b_trunc and h_trunc else ("base" if b_trunc else "head")
        return Change(label, "unknown", f"truncated on {side}")
    a, b = _loads(b_val), _loads(h_val)
    if _canonical(a) == _canonical(b):
        return None
    change = Change(label, "changed", "differs", base=b_val, head=h_val)
    found: list[tuple[str, Any, Any]] = []
    _json_paths(a, b, "$", found, options.max_paths)
    if len(found) > options.max_paths:
        found = found[: options.max_paths]
        change.paths_truncated = True
    change.paths = [p for p, _, _ in found]
    if isinstance(a, str) and isinstance(b, str):
        _text_diff(change, a, b, options)
    else:
        texts = [(x, y) for _, x, y in found if isinstance(x, str) and isinstance(y, str)]
        if len(texts) == 1:
            _text_diff(change, texts[0][0], texts[0][1], options)
    return change


def _side(span: _Span, key: str) -> tuple[bool, Any, dict[str, Any] | None, bool]:
    red = span.redacted.get(key)
    return (
        key in span.attrs,
        span.attrs.get(key),
        red if isinstance(red, dict) else ({} if red is not None else None),
        key in span.truncated,
    )


def _dropped(span: _Span) -> set[str]:
    """Attributes the redaction policy removed: gone from the span, listed in its map."""
    return {
        k
        for k, v in span.redacted.items()
        if isinstance(v, dict) and v.get("dropped") and k not in span.attrs
    }


def _plain(present: bool, value: Any) -> tuple[bool, Any, None, bool]:
    return present, value, None, False


def _compare_pair(
    pair: Pair, b: _Span, h: _Span, base: _Tree, head: _Tree, options: DiffOptions
) -> None:
    changes: list[Change] = []

    def add(change: Change | None) -> None:
        if change is not None:
            changes.append(change)

    add(compare_value("status", _plain(True, b.status), _plain(True, h.status), options))
    add(
        compare_value(
            "status_message",
            (
                b.status_message is not None,
                b.status_message,
                b.redacted.get("status_message"),
                False,
            ),
            (
                h.status_message is not None,
                h.status_message,
                h.redacted.get("status_message"),
                False,
            ),
            options,
        )
    )
    for key in (A.ERROR_TYPE, A.ERROR_MESSAGE):
        add(compare_value(key, _side(b, key), _side(h, key), options))
    add(
        compare_value(
            "failure_id",
            _plain(True, A.FAILURE_ID in b.attrs),
            _plain(True, A.FAILURE_ID in h.attrs),
            options,
        )
    )
    if b.kind == A.LLM or h.kind == A.LLM:
        add(compare_value(A.LLM_MODEL, _side(b, A.LLM_MODEL), _side(h, A.LLM_MODEL), options))
        # Usage is informational, like timing (a step served from a recording records
        # none): reported per pair, never a difference by itself.
        for field_name, key in _USAGE_FIELDS:
            bv, hv = b.attrs.get(key), h.attrs.get(key)
            if bv != hv:
                entry: dict[str, Any] = {"base": bv, "head": hv}
                if (
                    isinstance(bv, (int, float))
                    and isinstance(hv, (int, float))
                    and not isinstance(bv, bool)
                    and not isinstance(hv, bool)
                ):
                    entry["delta"] = hv - bv
                pair.usage[field_name] = entry
    default_names = (
        b.kind == A.LLM
        and b.name == f"llm:{b.attrs.get(A.LLM_MODEL)}"
        and h.name == f"llm:{h.attrs.get(A.LLM_MODEL)}"
    )
    if not default_names:
        add(compare_value("name", _plain(True, b.name), _plain(True, h.name), options))
    payload = INPUT_KEYS.get(b.kind, ()) + OUTPUT_KEYS.get(b.kind, ())
    for key in payload:
        add(compare_value(key, _side(b, key), _side(h, key), options))
    others = sorted(
        k
        for k in set(b.attrs) | set(h.attrs) | _dropped(b) | _dropped(h)
        if k not in _FIELD_KEYS
        and k not in payload
        and k not in _VOLATILE_KEYS
        and not k.startswith(_VOLATILE_PREFIXES)
    )
    for key in others:
        add(compare_value(key, _side(b, key), _side(h, key), options))
    add(
        compare_value(
            "span_events.names",
            _plain(True, [e.get("name") for e in b.span_events]),
            _plain(True, [e.get("name") for e in h.span_events]),
            options,
        )
    )
    for i in range(min(len(b.span_events), len(h.span_events))):
        ba = b.span_events[i].get("attributes") or {}
        ha = h.span_events[i].get("attributes") or {}
        for key in sorted(set(ba) | set(ha)):
            label = f"events[{i}].{key}"
            br, hr = b.redacted.get(label), h.redacted.get(label)
            add(
                compare_value(
                    label,
                    (
                        key in ba,
                        ba.get(key),
                        br if br is None or isinstance(br, dict) else {},
                        False,
                    ),
                    (
                        key in ha,
                        ha.get(key),
                        hr if hr is None or isinstance(hr, dict) else {},
                        False,
                    ),
                    options,
                )
            )
    pair.changes = changes
    if any(c.status == "changed" for c in changes):
        pair.status = "changed"
    elif changes:
        pair.status = "unknown"
    else:
        pair.status = "same"
    if b.end is not None and h.end is not None:
        pair.duration_delta_ms = ((h.end - h.start) - (b.end - b.start)) / 1e6
    if base.run_start is not None and head.run_start is not None:
        pair.start_offset_delta_ms = (
            (h.start - int(head.run_start)) - (b.start - int(base.run_start))
        ) / 1e6


# --- the diff ---------------------------------------------------------------------------


def _replay_info(tree: _Tree) -> tuple[str | None, str | None]:
    if tree.root is None:
        return None, None
    src = tree.root.attrs.get(A.REPLAY_SOURCE_RUN)
    mode = tree.root.attrs.get(A.REPLAY_MODE)
    return (str(src) if src is not None else None), (str(mode) if mode is not None else None)


def diff_runs(
    base: Mapping[str, Any], head: Mapping[str, Any], options: DiffOptions | None = None
) -> RunDiff:
    """Compare two run documents (``GET /v1/runs/{id}`` with payloads, or saved
    recordings). Raises :class:`DiffTooLarge` before comparing if either is over a limit."""
    options = options or DiffOptions()
    check_limits(base, options, "base")
    check_limits(head, options, "head")
    if base is head:
        return same_run(base)
    token = _difflib_left.set(options.max_difflib_total_chars)
    try:
        return _diff(base, head, options)
    finally:
        _difflib_left.reset(token)


def unfinished_state(run: Mapping[str, Any]) -> str | None:
    """``"running"`` or ``"abandoned"`` if the run hadn't finished, else None. A document
    without a status or end time (an old saved file) is not flagged."""
    status = run.get("status")
    if status in ("running", "abandoned"):
        return str(status)
    if "end_time_ns" in run and run.get("end_time_ns") is None and status is None:
        return "running"
    return None


def _unfinished(
    base: Mapping[str, Any], head: Mapping[str, Any], warnings: list[str]
) -> dict[str, str]:
    out: dict[str, str] = {}
    for side, run in (("base", base), ("head", head)):
        state = unfinished_state(run)
        if state is None:
            continue
        out[side] = state
        if state == "running":
            warnings.append(
                f"{side} run is still running (no run end recorded yet); spans may still "
                "arrive, so this compares the run so far"
            )
        else:
            warnings.append(
                f"{side} run never finished (abandoned: no run end and no new spans for a "
                "while); this compares what was recorded"
            )
    return out


def _diff(base: Mapping[str, Any], head: Mapping[str, Any], options: DiffOptions) -> RunDiff:
    bt, ht = _Tree(base), _Tree(head)
    base_id, head_id = str(base.get("id")), str(head.get("id"))
    warnings: list[str] = []
    unfinished = _unfinished(base, head, warnings)
    for side, run, tree in (("base", base, bt), ("head", head, ht)):
        dropped = int(run.get("dropped_spans") or 0)
        if dropped > 0:
            warnings.append(
                f"{side} run is an incomplete recording ({dropped} spans dropped); "
                "missing spans show up as added or removed"
            )
        if tree.root is None:
            warnings.append(f"{side} run has no run span yet")
        count = int(run.get("event_count") or 0)
        if run.get("events_limit") is not None or len(tree.spans) < count:
            warnings.append(
                f"{side} document holds {len(tree.spans)} of {count} spans; "
                "fetch it without paging for a complete diff"
            )

    # Replay or fork pairs, in either orientation.
    pairing: Pairing = "generic"
    fixed: dict[str, tuple[str, int, str | None]] = {}
    head_src, head_mode = _replay_info(ht)
    base_src, base_mode = _replay_info(bt)
    if head_src == base_id:
        fixed = _replay_pairs(bt, ht)
        pairing = "fork" if head_mode == "fork" else "replay"
    elif base_src == head_id:
        inverse = _replay_pairs(ht, bt)  # head span -> (base span, step, source)
        fixed = {b: (h, step, src) for h, (b, step, src) in inverse.items()}
        pairing = "fork" if base_mode == "fork" else "replay"

    b2h: dict[str, tuple[str, str]] = {}
    h2b: dict[str, str] = {}
    step_of: dict[str, tuple[int, str | None]] = {}
    for b, (h, step, src) in fixed.items():
        if h in h2b:
            continue
        b2h[b] = (h, "replay_step")
        h2b[h] = b
        step_of[b] = (step, src)
    queue: list[tuple[str | None, str | None]] = [
        (None, None),
        *((b, h) for b, (h, _) in b2h.items()),
    ]
    while queue:
        pb, ph = queue.pop(0)
        kids_b = [c for c in bt.children.get(pb, []) if c not in b2h]
        kids_h = [c for c in ht.children.get(ph, []) if c not in h2b]
        for b, h, how in match_siblings(bt, ht, kids_b, kids_h):
            b2h[b] = (
                h,
                "root" if pb is None and how != "lcs" and bt.spans[b].kind == A.RUN else how,
            )
            h2b[h] = b
            queue.append((b, h))

    pairs: list[Pair] = []
    emitted_b: set[str] = set()
    emitted_h: set[str] = set()

    def emit_pair(b: str, h: str, depth: int) -> None:
        bs, hs = bt.spans[b], ht.spans[h]
        how = b2h[b][1]
        pair = Pair(b, h, hs.kind, hs.name, "same", how, depth)
        if b in step_of:
            pair.replay_step, pair.replay_source = step_of[b]
        _compare_pair(pair, bs, hs, bt, ht, options)
        pairs.append(pair)
        emitted_b.add(b)
        emitted_h.add(h)
        walk(b, h, depth + 1)

    def emit_one(tree: _Tree, sid: str, side: Literal["base", "head"], depth: int) -> None:
        s = tree.spans[sid]
        status: PairStatus = "removed" if side == "base" else "added"
        pair = Pair(
            sid if side == "base" else None,
            sid if side == "head" else None,
            s.kind,
            s.name,
            status,
            None,
            depth,
            subtree_size=tree.subtree_size(sid),
        )
        pairs.append(pair)
        (emitted_b if side == "base" else emitted_h).add(sid)

    def walk(pb: str | None, ph: str | None, depth: int) -> None:
        kids_b = bt.children.get(pb, []) if pb is not None or ph is None else []
        kids_h = ht.children.get(ph, []) if ph is not None or pb is None else []
        pos_h = {h: i for i, h in enumerate(kids_h)}
        j = 0
        for b in kids_b:
            if b in emitted_b:
                continue
            h = b2h.get(b, (None, ""))[0]
            if h is None:
                emit_one(bt, b, "base", depth)
                continue
            if h in pos_h and pos_h[h] >= j:
                for k in kids_h[j : pos_h[h]]:
                    if k not in h2b and k not in emitted_h:
                        emit_one(ht, k, "head", depth)
                j = pos_h[h] + 1
            if h not in emitted_h:
                emit_pair(b, h, depth)
        for k in kids_h[j:]:
            if k not in h2b and k not in emitted_h:
                emit_one(ht, k, "head", depth)

    walk(None, None, 0)
    # Pairs whose parents weren't paired (replay steps moved under another span).
    for b, (h, _) in b2h.items():
        if b not in emitted_b and h not in emitted_h:
            emit_pair(b, h, 0)

    if pairing in ("replay", "fork"):
        for p in pairs:
            if p.replay_source == "cached" and any(
                c.status == "changed" and c.field in _FIELD_KEYS | {"status"} for c in p.changes
            ):
                warnings.append(
                    f"step {p.replay_step} was served from the recording but differs from it"
                )

    run_fields: dict[str, dict[str, Any]] = {}
    info: dict[str, dict[str, Any]] = {}
    usage = {"tokens_in", "tokens_out", "cost_usd"}
    for name in (*_RUN_FIELDS, "duration_ms"):
        bv, hv = base.get(name), head.get(name)
        if bv == hv:
            continue
        entry: dict[str, Any] = {"base": bv, "head": hv}
        if isinstance(bv, (int, float)) and isinstance(hv, (int, float)):
            entry["delta"] = hv - bv
        if name == "duration_ms" or name in usage:
            info[name] = entry
        else:
            run_fields[name] = entry
    if base.get("name") != head.get("name"):
        run_fields["name"] = {"base": base.get("name"), "head": head.get("name")}

    run_changes: list[Change] = []
    b_red = bt.root.redacted.get(A.RUN_METADATA) if bt.root else None
    h_red = ht.root.redacted.get(A.RUN_METADATA) if ht.root else None
    meta_change = compare_value(
        "metadata",
        (
            True,
            base.get("metadata") or {},
            b_red if b_red is None or isinstance(b_red, dict) else {},
            False,
        ),
        (
            True,
            head.get("metadata") or {},
            h_red if h_red is None or isinstance(h_red, dict) else {},
            False,
        ),
        options,
    )
    if meta_change is not None:
        run_changes.append(meta_change)

    return RunDiff(
        base_id, head_id, pairing, run_fields, run_changes, pairs, warnings, info, unfinished
    )


def same_run(run: Mapping[str, Any]) -> RunDiff:
    """The diff of a run with itself, without comparing values: every span is paired with
    itself as ``same``, and the result is ``same``, redacted and truncated values
    included (they are the same stored values). Works on a payload-free document, so the
    server answers ``GET /v1/runs/{id}/diff/{id}`` without loading payloads.
    """
    tree = _Tree(run)
    run_id = str(run.get("id"))
    warnings: list[str] = ["base and head are the same run; it was not compared value by value"]
    unfinished = _unfinished(run, run, warnings)
    if "base" in unfinished:  # one warning for one run
        warnings = [w for w in warnings if not w.startswith("head run ")]
    pairs: list[Pair] = []
    stack: list[tuple[str, int]] = [(sid, 0) for sid in reversed(tree.children.get(None, []))]
    while stack:
        sid, depth = stack.pop()
        span = tree.spans[sid]
        pair = Pair(sid, sid, span.kind, span.name, "same", "same_run", depth)
        if span.end is not None:
            pair.duration_delta_ms = 0.0
        pair.start_offset_delta_ms = 0.0
        pairs.append(pair)
        stack.extend((c, depth + 1) for c in reversed(tree.children.get(sid, [])))
    return RunDiff(run_id, run_id, "same_run", {}, [], pairs, warnings, {}, unfinished)


def diff_pair(
    base_event: Mapping[str, Any] | None,
    head_event: Mapping[str, Any] | None,
    options: DiffOptions | None = None,
    *,
    base_run_start: int | None = None,
    head_run_start: int | None = None,
) -> Pair:
    """Compare one span of each run (two events with payloads, as in a run document),
    with the same rules as :func:`diff_runs` uses for a matched pair, without matching
    the rest of the runs. With one event None, the other is reported added or removed.

    The result equals the whole-run diff's pair for the same two spans, except for what
    only whole-run matching knows: ``match`` and ``depth`` (left None and 0),
    ``replay_step`` and ``replay_source`` (set only when the runs are paired as a replay
    or fork; left None), and ``subtree_size`` of an added or removed span (left 1).
    """
    if base_event is None and head_event is None:
        raise ValueError("diff_pair needs at least one event")
    options = options or DiffOptions()
    if base_event is None or head_event is None:
        event = head_event if base_event is None else base_event
        assert event is not None
        tree = _Tree({"events": [event]})
        span = next(iter(tree.spans.values()))
        side_base = head_event is None
        return Pair(
            span.id if side_base else None,
            None if side_base else span.id,
            span.kind,
            span.name,
            "removed" if side_base else "added",
            None,
        )
    bt = _Tree({"events": [base_event], "start_time_ns": base_run_start})
    ht = _Tree({"events": [head_event], "start_time_ns": head_run_start})
    if base_run_start is None:
        bt.run_start = None
    if head_run_start is None:
        ht.run_start = None
    b, h = next(iter(bt.spans.values())), next(iter(ht.spans.values()))
    pair = Pair(b.id, h.id, h.kind, h.name, "same", None)
    token = _difflib_left.set(options.max_difflib_total_chars)
    try:
        _compare_pair(pair, b, h, bt, ht, options)
    finally:
        _difflib_left.reset(token)
    return pair


def iter_strings(value: Any) -> Iterator[str]:
    """Every string inside a diff result (for checks that nothing new is revealed)."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from iter_strings(v)
    elif isinstance(value, list):
        for v in value:
            yield from iter_strings(v)
