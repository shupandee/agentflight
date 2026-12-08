"""Run documents from a bundle file, for ``agentflight diff`` without a server.

A bundle (:mod:`agentflight.bundle`) holds runs and events as stored. The diff engine reads
the document ``GET /v1/runs/{id}`` returns, so this module builds the same document from
the bundle's lines: JSON payload attributes decoded, the ``truncated`` and ``redacted``
maps lifted out of the attributes, and the run totals (``event_count``, ``llm_calls``,
``errors``, tokens, cost) recomputed from the events the way the server does on ingest and
import. No database is involved.

``abandoned`` is not derived: a run that was still ``running`` when exported stays
``running`` here, because that decision needs the server's clock and threshold.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agentflight import attributes as A
from agentflight import bundle, jsonsafe
from agentflight.usage import count as usage_count

# The decompressed size at which a bundle file is refused before it fills memory. The diff
# engine has its own, tighter limit on the payload of a run.
MAX_BYTES = 1024 * 1024 * 1024

_RUN_ID = re.compile(r"[0-9a-f]{32}")
_SELECTOR = re.compile(r"(.+)#([0-9a-f]{32})")
# Attribute suffixes the server stores as JSON strings and returns decoded
# (``agentflight.server.service._JSON_SUFFIXES``).
_JSON_SUFFIXES = (
    ".metadata",
    ".messages",
    ".response",
    ".params",
    ".args",
    ".result",
    ".choice",
    ".old",
    ".new",
    ".input",
    ".output",
    ".truncated",
    ".redacted",
)
_REDACTED = "agentflight.redacted"


class BundleFileError(ValueError):
    """The file is not a usable bundle, or doesn't hold the run asked for."""


def split_selector(arg: str) -> tuple[str, str | None]:
    """``path#run_id`` as ``(path, run_id)``; an argument that names an existing file as
    it is, or has no 32-hex-character suffix, is returned whole."""
    match = _SELECTOR.fullmatch(arg)
    if match is None or Path(arg).is_file():
        return arg, None
    return match.group(1), match.group(2)


def is_bundle(path: str) -> bool:
    """True for a ``.afb.jsonl`` / ``.afb.jsonl.gz`` name, or an existing file that starts
    like a bundle (gzip, or a first line that is a bundle header)."""
    if path.endswith((bundle.SUFFIX, bundle.SUFFIX + ".gz")):
        return True
    try:
        with open(path, "rb") as fh:
            head = fh.read(2)
            if head == b"\x1f\x8b":
                return True
            first = head + fh.readline(1 << 20)
        doc = json.loads(first)
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("format") == bundle.FORMAT


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _duration_ms(start: int | None, end: int | None) -> float | None:
    return None if start is None or end is None else (end - start) / 1e6


def _event_doc(event: dict[str, Any]) -> dict[str, Any]:
    attrs = {
        k: jsonsafe.decode_or_keep(v) if k.endswith(_JSON_SUFFIXES) else v
        for k, v in event["attributes"].items()
    }
    truncated, redacted = attrs.get(A.TRUNCATED), attrs.get(_REDACTED)
    return {
        **{k: event[k] for k in bundle.EVENT_KEYS if k != "attributes"},
        "duration_ms": _duration_ms(event["start_time_ns"], event["end_time_ns"]),
        "attributes": attrs,
        "truncated": truncated if isinstance(truncated, dict) else {},
        "redacted": redacted if isinstance(redacted, dict) else {},
        "omitted": [],
    }


def _totals(events: Iterable[dict[str, Any]]) -> dict[str, Any]:
    count = llm = tool = error_events = 0
    tokens_in = tokens_out = 0
    cost: float | None = None
    cache_read: int | None = None
    cache_write: int | None = None
    failures: set[str] = set()
    for e in events:
        count += 1
        attrs = e["attributes"]
        if e["status"] == "error":
            error_events += 1
            failure = attrs.get(A.FAILURE_ID)
            failures.add(str(failure)[:255] if failure is not None else "span:" + e["span_id"])
        if e["kind"] == A.TOOL:
            tool += 1
        if e["kind"] != A.LLM:
            continue
        llm += 1
        tokens_in += _as_int(attrs.get(A.LLM_TOKENS_IN)) or 0
        tokens_out += _as_int(attrs.get(A.LLM_TOKENS_OUT)) or 0
        c = _as_float(attrs.get(A.LLM_COST_USD))
        if c is not None:
            cost = (cost or 0.0) + c
        r, w = (
            usage_count(attrs.get(A.LLM_CACHE_READ_TOKENS)),
            usage_count(attrs.get(A.LLM_CACHE_WRITE_TOKENS)),
        )
        if r is not None:
            cache_read = (cache_read or 0) + r
        if w is not None:
            cache_write = (cache_write or 0) + w
    return {
        "event_count": count,
        "llm_calls": llm,
        "tool_calls": tool,
        "errors": len(failures),
        "error_events": error_events,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "tokens_cache_read": cache_read,
        "tokens_cache_write": cache_write,
        "cost_usd": cost,
    }


def _run_doc(run: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    ordered = sorted(
        events, key=lambda e: (e["start_time_ns"], e["end_time_ns"] or 0, e["span_id"])
    )
    return {
        **run,
        "duration_ms": _duration_ms(run["start_time_ns"], run["end_time_ns"]),
        **_totals(ordered),
        "child_run_count": 0,
        "events": [_event_doc(e) for e in ordered],
        "events_offset": 0,
        "events_limit": None,
    }


def load_run(path: str, run_id: str | None = None) -> dict[str, Any]:
    """The run document of one run in the bundle at ``path`` (plain or gzipped).

    The whole file is read and checked (format, ``schema_version``, every run's
    ``content_sha256``, the file's ``sha256``). With no ``run_id`` the bundle must hold
    exactly one run; otherwise :class:`BundleFileError` lists the run ids to pick from.
    """
    summaries: list[tuple[str, str | None, int]] = []
    run: dict[str, Any] | None = None
    events: list[dict[str, Any]] = []
    kept: dict[str, Any] | None = None

    def finish() -> None:
        nonlocal kept
        if run is not None and wanted(run["id"]):
            kept = _run_doc(run, events)

    def wanted(rid: str) -> bool:
        # without a selector only a lone run is wanted; a second run makes it an error,
        # so its events are not kept
        return rid == run_id if run_id else len(summaries) == 1

    try:
        with open(path, "rb") as fh:
            for rec in bundle.read(fh, max_bytes=MAX_BYTES):
                if rec.type == "run":
                    finish()
                    run, events = rec.data["run"], []
                    summaries.append((run["id"], run["name"], rec.data["event_count"]))
                elif rec.type == "event":
                    if run is not None and wanted(run["id"]):
                        events.append(rec.data["event"])
                elif rec.type == "end":
                    finish()
    except OSError as exc:
        raise BundleFileError(f"can't read {path}: {exc.strerror or exc}") from exc
    except bundle.BundleError as exc:
        raise BundleFileError(f"{path} is not a usable bundle: {exc}") from exc
    if run_id is None and len(summaries) > 1:
        kept = None
    if run_id is not None:
        if kept is None:
            raise BundleFileError(f"{path} has no run {run_id}; it holds: " + _listing(summaries))
        return kept
    if len(summaries) != 1 or kept is None:
        if not summaries:
            raise BundleFileError(f"{path} holds no runs")
        raise BundleFileError(
            f"{path} holds {len(summaries)} runs; pick one with PATH#RUN_ID: " + _listing(summaries)
        )
    return kept


def _listing(summaries: list[tuple[str, str | None, int]], limit: int = 10) -> str:
    shown = [f"{rid} ({name or 'unnamed'}, {n} events)" for rid, name, n in summaries[:limit]]
    more = len(summaries) - limit
    return ", ".join(shown) + (f", and {more} more" if more > 0 else "")
