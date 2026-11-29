"""Replayable steps of a recorded run: the top-level model and tool calls, in order.

Pure Python with no SDK or server imports, so replay (``agentflight.replayer``) and run
diff (``agentflight.diff``) share one definition of a step.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agentflight import attributes as A

STEP_KINDS = (A.LLM, A.TOOL)
OUTPUT_KEY = {A.LLM: A.LLM_RESPONSE, A.TOOL: A.TOOL_RESULT}


@dataclass(frozen=True)
class Step:
    """One replayable model or tool call from a recorded run."""

    index: int
    kind: str  # "llm" or "tool"
    name: str  # model name or tool name
    span_id: str
    inputs: dict[str, Any]  # attribute key -> recorded value
    output: Any
    error: tuple[str, str] | None  # (type name, message) if the call failed
    truncated: dict[str, Any] = field(default_factory=dict)
    # attribute key -> {rules, count, ...}: values the server's redaction policy replaced
    redacted: dict[str, Any] = field(default_factory=dict)


def steps(events: list[dict[str, Any]]) -> list[Step]:
    by_id = {e["span_id"]: e for e in events}

    def inside_step(event: dict[str, Any]) -> bool:
        parent, seen = event.get("parent_span_id"), 0
        while parent in by_id and seen < 10_000:
            if by_id[parent]["kind"] in STEP_KINDS:
                return True
            parent, seen = by_id[parent].get("parent_span_id"), seen + 1
        return False

    candidates = [e for e in events if e.get("kind") in STEP_KINDS and not inside_step(e)]
    candidates.sort(key=lambda e: e.get("start_time_ns") or 0)
    steps = []
    for i, e in enumerate(candidates):
        attrs = e.get("attributes") or {}
        kind = e["kind"]
        if kind == A.LLM:
            name = str(attrs.get(A.LLM_MODEL, ""))
            inputs = {k: attrs[k] for k in (A.LLM_MESSAGES, A.LLM_PARAMS) if k in attrs}
        else:
            name = str(attrs.get(A.TOOL_NAME, ""))
            inputs = {k: attrs[k] for k in (A.TOOL_ARGS,) if k in attrs}
        error = None
        if e.get("status") == "error":
            error = (str(attrs.get(A.ERROR_TYPE, "Exception")), str(attrs.get(A.ERROR_MESSAGE, "")))
        steps.append(
            Step(
                index=i,
                kind=kind,
                name=name,
                span_id=e["span_id"],
                inputs=inputs,
                output=attrs.get(OUTPUT_KEY[kind]),
                error=error,
                truncated=dict(e.get("truncated") or {}),
                redacted=dict(e.get("redacted") or {}),
            )
        )
    return steps
