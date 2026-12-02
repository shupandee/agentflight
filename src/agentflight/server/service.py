"""Ingest and query logic, kept separate from the HTTP layer."""

from __future__ import annotations

import re
import time
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Select,
    Text,
    case,
    cast,
    delete,
    distinct,
    exists,
    false,
    func,
    or_,
    select,
)
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from agentflight import attributes as A
from agentflight import diff, jsonsafe, redaction
from agentflight.server.models import Event, Run
from agentflight.server.schemas import EventOut, RunDetail, RunSummary, SpanEventIn, SpanIn
from agentflight.usage import count as usage_count

# Stored run status from the root span's status. A root span that ended without setting a
# status is "unknown" (not "ok"): nothing reported success.
RUN_STATUS = {"ok": "ok", "error": "error", "unset": "unknown"}
# Root spans of other OpenTelemetry senders: unset is OpenTelemetry's normal success.
_OTEL_RUN_STATUS = {"ok": "ok", "error": "error", "unset": "ok"}
# Every status a client can see. "abandoned" is never stored: it's a "running" run with no
# span received for longer than the stale threshold, decided when the run is read.
STATUSES = ("running", "ok", "error", "unknown", "abandoned")


def _loads(value: Any) -> Any:
    """A stored JSON string decoded; the string itself when it isn't JSON, is nested
    deeper than ``jsonsafe.MAX_DEPTH``, or would decode to a lone surrogate."""
    return jsonsafe.decode_or_keep(value)


_CHUNK = 500  # ids per IN (...) clause


def _chunks(items: list[str]) -> Iterator[list[str]]:
    for i in range(0, len(items), _CHUNK):
        yield items[i : i + _CHUNK]


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_count(value: Any) -> int | None:
    """A token sub-count: a non-negative integer (not bool, float or string), else None."""
    return usage_count(value)


def _as_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)[:255]


_RUN_ID = re.compile(r"^[0-9a-f]{32}$")
_SPAN_ID = re.compile(r"^[0-9a-f]{16}$")


def _as_id(value: Any, pattern: re.Pattern[str]) -> str | None:
    """A trace/span id attribute if it is a well-formed hex id; else None (never an error:
    senders other than the SDK may put anything there)."""
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def extract_columns(kind: str, attributes: dict[str, Any]) -> dict[str, Any]:
    """Values copied from span attributes into event columns, so totals and filters are
    plain SQL. Malformed values from non-SDK senders become NULL instead of failing."""
    is_llm = kind == A.LLM
    return {
        "model": _as_str(attributes.get(A.LLM_MODEL)) if is_llm else None,
        "tool_name": _as_str(attributes.get(A.TOOL_NAME)) if kind == A.TOOL else None,
        "tokens_in": _as_int(attributes.get(A.LLM_TOKENS_IN)) if is_llm else None,
        "tokens_out": _as_int(attributes.get(A.LLM_TOKENS_OUT)) if is_llm else None,
        "tokens_cache_read": _as_count(attributes.get(A.LLM_CACHE_READ_TOKENS)) if is_llm else None,
        "tokens_cache_write": (
            _as_count(attributes.get(A.LLM_CACHE_WRITE_TOKENS)) if is_llm else None
        ),
        "cost_usd": _as_float(attributes.get(A.LLM_COST_USD)) if is_llm else None,
        "failure_id": _as_str(attributes.get(A.FAILURE_ID)),
    }


def recompute_totals(session: Session, run_ids: list[str]) -> None:
    """Recompute the stored totals of these runs from their events, in SQL.

    Totals are never incremented: ingest is idempotent and spans can be re-sent or
    updated, and distinct failures aren't additive, so each touched run is recomputed.
    """
    is_error = Event.status == "error"
    failure_key = case((is_error, func.coalesce(Event.failure_id, "span:" + Event.span_id)))
    totals = select(
        Event.run_id,
        func.count().label("event_count"),
        func.coalesce(func.sum(case((Event.kind == A.LLM, 1), else_=0)), 0),
        func.coalesce(func.sum(case((Event.kind == A.TOOL, 1), else_=0)), 0),
        func.count(distinct(failure_key)),
        func.coalesce(func.sum(case((is_error, 1), else_=0)), 0),
        func.coalesce(func.sum(Event.tokens_in), 0),
        func.coalesce(func.sum(Event.tokens_out), 0),
        func.sum(Event.cost_usd),
        func.sum(Event.tokens_cache_read),
        func.sum(Event.tokens_cache_write),
    ).group_by(Event.run_id)
    for chunk in _chunks(run_ids):
        found = {row[0]: row[1:] for row in session.execute(totals.where(Event.run_id.in_(chunk)))}
        for run_id in chunk:
            run = session.get(Run, run_id)
            if run is None:
                continue
            values = found.get(run_id)
            counts = [int(v) for v in values[:7]] if values else [0] * 7
            (
                run.event_count,
                run.llm_calls,
                run.tool_calls,
                run.errors,
                run.error_events,
                run.tokens_in,
                run.tokens_out,
            ) = counts
            cost = values[7] if values else None
            run.cost_usd = None if cost is None else float(cost)
            # NULL (not 0) when no event of the run reported a cache sub-count.
            cache_read = values[8] if values else None
            cache_write = values[9] if values else None
            run.tokens_cache_read = None if cache_read is None else int(cache_read)
            run.tokens_cache_write = None if cache_write is None else int(cache_write)


class IngestConflict(Exception):
    """A batch kept colliding with concurrent writes of the same runs or spans, after
    ``INGEST_ATTEMPTS`` tries. Nothing of the batch was stored; the request is retryable
    (the HTTP layer answers ``503`` with ``Retry-After``)."""


# Tries of one batch when it collides with a concurrent write (rolled back in between).
INGEST_ATTEMPTS = 3
# Postgres SQLSTATEs of a transaction that lost to a concurrent one and can be re-run:
# deadlock_detected, serialization_failure.
_RETRYABLE_SQLSTATES = frozenset({"40P01", "40001"})


def is_retryable_conflict(exc: BaseException) -> bool:
    """A write that collided with a concurrent one and is worth re-running: a unique key
    another transaction inserted first, or a Postgres deadlock/serialization failure.
    (SQLite's ``database is locked`` is not: the busy timeout has already waited.)"""
    if isinstance(exc, IntegrityError):
        return True
    if isinstance(exc, OperationalError):
        orig = getattr(exc, "orig", None)
        code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
        return code in _RETRYABLE_SQLSTATES
    return False


def ingest_spans(
    session: Session, spans: list[SpanIn], roots: Collection[tuple[str, str]] = ()
) -> list[str]:
    """Upsert spans as events, creating/updating their runs. Idempotent per span id.

    The whole batch is looked up with one query per table, flushed once, and the totals of
    every run it touches are recomputed in SQL.

    A span closes its run when it is an AgentFlight run span (``agentflight.kind=run``) or
    its ``(trace_id, span_id)`` is in ``roots``: root spans from other OpenTelemetry
    senders, which keep their own kind. For those, an unset status means the run ended
    normally (``ok``), as in OpenTelemetry, rather than ``unknown``.

    Safe against concurrent batches for the same new run or the same spans (several
    senders, or exporters in several processes sharing a trace):

    - Postgres: the batch's runs are created with insert-or-ignore and locked (``SELECT ...
      FOR UPDATE``, in id order) before their events are read, so batches for the same run
      take turns.
    - SQLite: the batch reads without the write lock, as before 0.5.1 (taking it before
      the reads cost throughput with many senders). A batch that then inserts a run or
      span a concurrent batch stored first fails with a unique-key error and is redone,
      reading again. Nothing written depends on a stale read: totals are recomputed in SQL
      inside the write transaction, which sees every committed batch (SQLite has one
      writer at a time), and a run's start is lowered with a SQL expression against the
      stored value.

    A batch that collides with a concurrent write (unique key; on Postgres also a deadlock
    or serialization failure) is rolled back and re-run, up to ``INGEST_ATTEMPTS`` times;
    then :class:`IngestConflict`.
    """
    for attempt in range(1, INGEST_ATTEMPTS + 1):
        try:
            return _ingest_once(session, spans, roots)
        except (IntegrityError, OperationalError) as exc:
            session.rollback()  # the session is unusable until then; drops pending rows
            if not is_retryable_conflict(exc):
                raise
            if attempt == INGEST_ATTEMPTS:
                raise IngestConflict(
                    f"the batch collided with concurrent writes {attempt} times"
                ) from exc
    raise AssertionError("unreachable")


def _insert_missing_runs(session: Session, run_ids: list[str]) -> None:
    """Create the runs that don't exist yet, ignoring ones a concurrent batch created
    (``INSERT ... ON CONFLICT DO NOTHING``), in id order so concurrent batches take their
    locks in the same order."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        stmt: Any = postgresql.insert(Run).on_conflict_do_nothing(index_elements=[Run.id])
    elif dialect == "sqlite":
        stmt = sqlite.insert(Run).on_conflict_do_nothing(index_elements=[Run.id])
    else:  # other databases: _ingest_once adds missing runs itself
        return
    for chunk in _chunks(run_ids):
        rows = [{"id": run_id, "status": "running", "metadata_": {}} for run_id in chunk]
        session.execute(stmt, rows)


def _ingest_once(
    session: Session, spans: list[SpanIn], roots: Collection[tuple[str, str]]
) -> list[str]:
    run_ids = list(dict.fromkeys(s.trace_id for s in spans))
    span_ids = list(dict.fromkeys(s.span_id for s in spans))
    locked = sorted(run_ids)
    # SQLite runs one write transaction at a time: taking its write lock before the reads
    # (with the insert below) costs throughput with many senders, and an insert that lost
    # a race just fails and is redone by ingest_spans. Postgres locks the batch's runs.
    lock_runs = session.get_bind().dialect.name != "sqlite"
    if lock_runs:
        _insert_missing_runs(session, locked)
    runs: dict[str, Run] = {}
    for chunk in _chunks(locked):
        run_query = select(Run).where(Run.id.in_(chunk)).order_by(Run.id)
        if lock_runs:
            run_query = run_query.with_for_update()
        run_query = run_query.execution_options(populate_existing=True)
        runs.update((r.id, r) for r in session.scalars(run_query))
    # On Postgres, read after the runs are locked: a concurrent batch for them has committed.
    events: dict[tuple[str, str], Event] = {}
    for run_chunk in _chunks(run_ids):
        for span_chunk in _chunks(span_ids):
            query = (
                select(Event)
                .where(Event.run_id.in_(run_chunk), Event.span_id.in_(span_chunk))
                .execution_options(populate_existing=True)
            )
            events.update(((e.span_id, e.run_id), e) for e in session.scalars(query))

    now = time.time_ns()
    stored = set(runs)  # rows read from the database (the others are inserted below)
    rooted: set[str] = set()  # runs whose run span is in this batch
    earliest: dict[str, int] = {}  # earliest start of the batch's other spans, per run
    for span in spans:
        run = runs.get(span.trace_id)
        if run is None:
            run = Run(id=span.trace_id, status="running", metadata_={})
            session.add(run)
            runs[span.trace_id] = run
        run.last_seen_ns = now

        kind = str(span.attributes.get(A.KIND, "span"))[:16]
        if kind == A.RUN or (span.trace_id, span.span_id) in roots:
            run.name = str(span.attributes.get(A.RUN_NAME, span.name))[:255]
            run.root_span_id = span.span_id
            run.start_time_ns = span.start_time_ns
            run.end_time_ns = span.end_time_ns
            status = RUN_STATUS[span.status] if kind == A.RUN else _OTEL_RUN_STATUS[span.status]
            run.status = status if span.end_time_ns else "running"
            meta = _loads(span.attributes.get(A.RUN_METADATA, {}))
            run.metadata_ = meta if isinstance(meta, dict) else {"value": meta}
            dropped = _as_int(span.attributes.get(A.RUN_DROPPED_SPANS)) or 0
            run.dropped_spans = min(max(dropped, 0), 2**31 - 1)
            parent_run = _as_id(span.attributes.get(A.RUN_PARENT_RUN_ID), _RUN_ID)
            if parent_run == run.id:  # a run is never its own parent
                parent_run = None
            run.parent_run_id = parent_run
            parent_span = _as_id(span.attributes.get(A.RUN_PARENT_SPAN_ID), _SPAN_ID)
            run.parent_span_id = parent_span if parent_run else None
            inferred = span.attributes.get(A.RUN_PARENT_SOURCE) == A.PARENT_INFERRED
            source = A.PARENT_INFERRED if inferred else A.PARENT_EXPLICIT
            run.parent_source = source if parent_run else None
            rooted.add(run.id)
        else:
            if run.start_time_ns is None or span.start_time_ns < run.start_time_ns:
                run.start_time_ns = span.start_time_ns
            first = earliest.get(run.id)
            earliest[run.id] = (
                span.start_time_ns if first is None else min(first, span.start_time_ns)
            )

        key = (span.span_id, span.trace_id)
        event = events.get(key)
        if event is None:
            event = Event(span_id=span.span_id, run_id=span.trace_id)
            session.add(event)
            events[key] = event
        event.parent_span_id = span.parent_span_id
        event.kind = kind
        event.name = span.name
        event.status = span.status
        event.status_message = span.status_message
        event.start_time_ns = span.start_time_ns
        event.end_time_ns = span.end_time_ns
        event.attributes = span.attributes
        event.span_events = [e.model_dump() for e in span.events]
        for column, value in extract_columns(kind, span.attributes).items():
            setattr(event, column, value)
    start_col = Run.start_time_ns
    for run_id, start in earliest.items():
        if run_id in stored and run_id not in rooted:
            # Against the stored value at write time, not the one read above: on SQLite a
            # batch reads without the write lock, and a concurrent batch may have moved the
            # start (its run span) since; writing the value computed here would undo that.
            later = or_(start_col.is_(None), start_col > start)
            runs[run_id].start_time_ns = case((later, start), else_=start_col)
    session.flush()
    recompute_totals(session, run_ids)
    session.commit()
    return run_ids


def _duration_ms(start: int | None, end: int | None) -> float | None:
    if start is None or end is None:
        return None
    return (end - start) / 1e6


@dataclass
class Redacted:
    """``redact_spans`` result: spans to store, and why the others were rejected."""

    spans: list[SpanIn]
    rejected: list[str]


def is_database_locked(exc: BaseException) -> bool:
    """Whether a database error is SQLite's ``database is locked`` (or ``database table is
    locked``): the busy timeout ran out while another connection held the write lock."""
    orig = getattr(exc, "orig", None)
    message = str(orig if orig is not None else exc).lower()
    return "database is locked" in message or "database table is locked" in message


def strip_import_attributes(spans: list[SpanIn]) -> int:
    """Remove client-sent ``agentflight.import.*`` span attributes, in place; return how
    many. Those keys are import provenance, written only by the server's importer: they
    are protected from redaction and partly left out of content hashes, so a client must
    not be able to set them."""
    stripped = 0
    for span in spans:
        keys = [k for k in span.attributes if k.startswith(A.IMPORT_PREFIX)]
        for key in keys:
            del span.attributes[key]
        stripped += len(keys)
    return stripped


def redact_spans(
    policy: redaction.Policy | None, spans: list[SpanIn], max_chars: int | None
) -> Redacted:
    """Apply the server's redaction policy to a batch before anything is stored or derived.

    Without a policy, spans pass through unchanged. A span is rejected only in
    ``on_error="reject"`` mode; the reason names the span and the attribute, never a value.
    """
    if policy is None:
        return Redacted(spans, [])
    kept: list[SpanIn] = []
    rejected: list[str] = []
    for span in spans:
        result = redaction.redact_span_parts(
            policy,
            span.attributes,
            [(e.name, e.time_ns, e.attributes) for e in span.events],
            span.status_message,
            max_chars=max_chars,
        )
        if result.error is not None:
            rejected.append(f"span {span.span_id}: {result.error}")
            continue
        kept.append(
            span.model_copy(
                update={
                    "attributes": result.attributes,
                    "events": [SpanEventIn.model_construct(**e) for e in result.events],
                    "status_message": result.status_message,
                }
            )
        )
    return Redacted(kept, rejected)


def event_out(event: Event) -> EventOut:
    attrs = {k: _loads(v) if k.endswith(_JSON_SUFFIXES) else v for k, v in event.attributes.items()}
    truncated = attrs.get(A.TRUNCATED)
    redacted = attrs.get(redaction.REDACTED)
    return EventOut(
        span_id=event.span_id,
        parent_span_id=event.parent_span_id,
        kind=event.kind,
        name=event.name,
        status=event.status,
        status_message=event.status_message,
        start_time_ns=event.start_time_ns,
        end_time_ns=event.end_time_ns,
        duration_ms=_duration_ms(event.start_time_ns, event.end_time_ns),
        attributes=attrs,
        truncated=truncated if isinstance(truncated, dict) else {},
        redacted=redacted if isinstance(redacted, dict) else {},
        span_events=event.span_events,
    )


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


def shown_status(run: Run, abandoned_before_ns: int | None) -> str:
    if (
        run.status == "running"
        and abandoned_before_ns is not None
        and run.last_seen_ns is not None
        and run.last_seen_ns < abandoned_before_ns
    ):
        return "abandoned"
    return run.status


def summarize(run: Run, abandoned_before_ns: int | None = None) -> RunSummary:
    return RunSummary(
        id=run.id,
        name=run.name,
        status=shown_status(run, abandoned_before_ns),
        last_seen_ns=run.last_seen_ns,
        root_span_id=run.root_span_id,
        start_time_ns=run.start_time_ns,
        end_time_ns=run.end_time_ns,
        duration_ms=_duration_ms(run.start_time_ns, run.end_time_ns),
        metadata=run.metadata_ or {},
        event_count=run.event_count,
        llm_calls=run.llm_calls,
        tool_calls=run.tool_calls,
        errors=run.errors,
        error_events=run.error_events,
        tokens_in=run.tokens_in,
        tokens_out=run.tokens_out,
        tokens_cache_read=run.tokens_cache_read,
        tokens_cache_write=run.tokens_cache_write,
        cost_usd=run.cost_usd,
        dropped_spans=run.dropped_spans or 0,
        parent_run_id=run.parent_run_id,
        parent_span_id=run.parent_span_id,
        parent_source=run.parent_source,
    )


META_KEY_PATTERN = r"^[A-Za-z0-9_.-]{1,64}$"


@dataclass(frozen=True)
class RunFilters:
    """Filters for :func:`list_runs`. Every set field must match (AND)."""

    status: str | None = None
    name: str | None = None  # case-insensitive substring
    since_ns: int | None = None  # run started at or after
    until_ns: int | None = None  # run started before
    has_errors: bool | None = None
    model: str | None = None  # some LLM call used this model
    tool: str | None = None  # some tool call had this name
    metadata: tuple[tuple[str, str], ...] = ()  # string metadata values, exact match
    parent_run_id: str | None = None  # sub-agent runs started by this run
    has_parent: bool | None = None  # True: only sub-agent runs; False: only top-level runs


def _status_filter(status: str, abandoned_before_ns: int | None) -> ColumnElement[bool]:
    running = Run.status == "running"
    if status == "abandoned":
        if abandoned_before_ns is None:
            return false()
        return running & (Run.last_seen_ns < abandoned_before_ns)
    if status == "running" and abandoned_before_ns is not None:
        return running & (Run.last_seen_ns.is_(None) | (Run.last_seen_ns >= abandoned_before_ns))
    return Run.status == status


def _filtered(query: Select[Any], f: RunFilters, abandoned_before_ns: int | None) -> Select[Any]:
    if f.status:
        query = query.where(_status_filter(f.status, abandoned_before_ns))
    if f.name:
        query = query.where(Run.name.icontains(f.name, autoescape=True))
    if f.since_ns is not None:
        query = query.where(Run.start_time_ns >= f.since_ns)
    if f.until_ns is not None:
        query = query.where(Run.start_time_ns < f.until_ns)
    if f.has_errors is not None:
        query = query.where(Run.errors > 0 if f.has_errors else Run.errors == 0)
    if f.model:
        query = query.where(exists().where(Event.run_id == Run.id, Event.model == f.model))
    if f.tool:
        query = query.where(exists().where(Event.run_id == Run.id, Event.tool_name == f.tool))
    for key, value in f.metadata:
        query = query.where(Run.metadata_[key].as_string() == value)
    if f.parent_run_id:
        query = query.where(Run.parent_run_id == f.parent_run_id)
    if f.has_parent is not None:
        query = query.where(
            Run.parent_run_id.is_not(None) if f.has_parent else Run.parent_run_id.is_(None)
        )
    return query


def list_runs(
    session: Session,
    *,
    limit: int,
    offset: int,
    filters: RunFilters | None = None,
    abandoned_before_ns: int | None = None,
) -> tuple[list[RunSummary], int]:
    f = filters or RunFilters()
    query = _filtered(select(Run), f, abandoned_before_ns)
    count_query = _filtered(select(func.count()).select_from(Run), f, abandoned_before_ns)
    query = query.order_by(Run.start_time_ns.desc(), Run.id).limit(limit).offset(offset)
    runs = session.scalars(query).all()
    total = session.scalar(count_query) or 0
    return [summarize(r, abandoned_before_ns) for r in runs], total


# Attribute suffixes that hold recorded payloads (messages, outputs, args...). Left out of
# events when a caller asks for ``payloads=False``.
_PAYLOAD_SUFFIXES = tuple(s for s in _JSON_SUFFIXES if s not in (".truncated", ".redacted"))


def _without_payloads(event: EventOut) -> EventOut:
    omitted = [k for k in event.attributes if k.endswith(_PAYLOAD_SUFFIXES)]
    if event.span_events:
        omitted.append("span_events")
    attrs = {k: v for k, v in event.attributes.items() if not k.endswith(_PAYLOAD_SUFFIXES)}
    return event.model_copy(update={"attributes": attrs, "span_events": [], "omitted": omitted})


def get_run(
    session: Session,
    run_id: str,
    *,
    events_limit: int | None = None,
    events_offset: int = 0,
    payloads: bool = True,
    abandoned_before_ns: int | None = None,
) -> RunDetail | None:
    """One run with its events in start order. By default every event with its payloads
    (what replay needs); ``events_limit``/``events_offset`` page them and
    ``payloads=False`` leaves recorded payloads out."""
    run = session.get(Run, run_id)
    if run is None:
        return None
    query = (
        select(Event)
        .where(Event.run_id == run_id)
        .order_by(Event.start_time_ns, func.coalesce(Event.end_time_ns, 0), Event.span_id)
        .offset(events_offset)
    )
    if events_limit is not None:
        query = query.limit(events_limit)
    events = [event_out(e) for e in session.scalars(query)]
    if not payloads:
        events = [_without_payloads(e) for e in events]
    return RunDetail(
        **summarize(run, abandoned_before_ns).model_dump(),
        child_run_count=count_child_runs(session, run_id),
        events=events,
        events_offset=events_offset,
        events_limit=events_limit,
    )


def count_child_runs(session: Session, run_id: str) -> int:
    """How many stored runs name ``run_id`` as their parent."""
    return (
        session.scalar(select(func.count()).select_from(Run).where(Run.parent_run_id == run_id))
        or 0
    )


def child_runs(
    session: Session, run_id: str, *, limit: int, abandoned_before_ns: int | None = None
) -> list[RunSummary]:
    """The runs started by ``run_id`` (oldest first), at most ``limit``."""
    query = (
        select(Run)
        .where(Run.parent_run_id == run_id)
        .order_by(Run.start_time_ns, Run.id)
        .limit(limit)
    )
    return [summarize(r, abandoned_before_ns) for r in session.scalars(query)]


def span_tree_order(
    session: Session, run_id: str, root: str | None = None
) -> list[tuple[str, int]]:
    """Every span of a run as ``(span_id, depth)`` in tree order (depth-first, siblings by
    start time).

    Reads only ids, parents and start times, so a page of the tree can be fetched without
    loading every event. Spans whose parent isn't in the run (not received yet, or from
    another service) start their own subtree at depth 0, as do spans caught in a parent
    cycle.

    With ``root``, only that span's subtree (depth 0 is ``root``). ``root`` may also be a
    parent span id that isn't stored (yet): then the spans waiting for it, at depth 0.
    """
    rows = session.execute(
        select(Event.span_id, Event.parent_span_id)
        .where(Event.run_id == run_id)
        .order_by(Event.start_time_ns, func.coalesce(Event.end_time_ns, 0), Event.span_id)
    ).all()
    ids = {span_id for span_id, _ in rows}
    children: dict[str | None, list[str]] = {}
    waiting: dict[str, list[str]] = {}  # missing parent -> spans that name it
    for span_id, parent in rows:
        key = parent if parent in ids and parent != span_id else None
        children.setdefault(key, []).append(span_id)
        if parent is not None and parent not in ids:
            waiting.setdefault(parent, []).append(span_id)
    order: list[tuple[str, int]] = []
    seen: set[str] = set()

    def walk(roots: list[str]) -> None:
        stack = [(span_id, 0) for span_id in reversed(roots)]
        while stack:
            span_id, depth = stack.pop()
            if span_id in seen:
                continue
            seen.add(span_id)
            order.append((span_id, depth))
            stack.extend((c, depth + 1) for c in reversed(children.get(span_id, [])))

    if root is not None:
        walk([root] if root in ids else waiting.get(root, []))
        return order
    walk(children.get(None, []))
    if len(seen) < len(rows):  # cycles: nothing in them is reachable from a root
        walk([span_id for span_id, _ in rows if span_id not in seen])
    return order


def get_run_tree_page(
    session: Session,
    run_id: str,
    *,
    offset: int,
    limit: int,
    abandoned_before_ns: int | None = None,
    root: str | None = None,
) -> tuple[RunDetail, list[int], int] | None:
    """A page of a run's events in tree order, without payloads, each one's depth, and how
    many events the (sub)tree has. ``root`` limits it to one span's subtree (see
    :func:`span_tree_order`)."""
    run = session.get(Run, run_id)
    if run is None:
        return None
    order = span_tree_order(session, run_id, root)
    page = order[offset : offset + limit]
    wanted = [span_id for span_id, _ in page]
    loaded = {
        e.span_id: e
        for e in session.scalars(
            select(Event).where(Event.run_id == run_id, Event.span_id.in_(wanted))
        )
    }
    events = [_without_payloads(event_out(loaded[s])) for s in wanted if s in loaded]
    detail = RunDetail(
        **summarize(run, abandoned_before_ns).model_dump(),
        child_run_count=count_child_runs(session, run_id),
        events=events,
        events_offset=offset,
        events_limit=limit,
    )
    return detail, [depth for span_id, depth in page if span_id in loaded], len(order)


def get_event(session: Session, run_id: str, span_id: str) -> EventOut | None:
    """One event with all of its payloads."""
    event = session.get(Event, (span_id, run_id))
    return None if event is None else event_out(event)


def delete_run(session: Session, run_id: str) -> bool:
    """Delete a run and all of its events. Returns False if it didn't exist."""
    if session.get(Run, run_id) is None:
        return False
    session.execute(delete(Event).where(Event.run_id == run_id))
    session.execute(delete(Run).where(Run.id == run_id))
    session.commit()
    return True


def cleanup_expired(session: Session, *, cutoff_ns: int, dry_run: bool = False) -> int:
    """Delete runs that ended (or, if unfinished, started) before ``cutoff_ns``.

    Runs with no timestamps at all are kept. Returns the number of runs affected.
    """
    expired = select(Run.id).where(
        or_(
            Run.end_time_ns < cutoff_ns,
            (Run.end_time_ns.is_(None)) & (Run.start_time_ns < cutoff_ns),
        )
    )
    ids = list(session.scalars(expired))
    if dry_run or not ids:
        return len(ids)
    for start in range(0, len(ids), 500):
        chunk = ids[start : start + 500]
        session.execute(delete(Event).where(Event.run_id.in_(chunk)))
        session.execute(delete(Run).where(Run.id.in_(chunk)))
    session.commit()
    return len(ids)


# --- run diff ---------------------------------------------------------------------------


class DiffRunNotFound(LookupError):
    """A run id in a diff request is malformed or not stored (always a 404)."""


def valid_run_id(run_id: str) -> bool:
    return bool(_RUN_ID.fullmatch(run_id))


def valid_span_id(span_id: str) -> bool:
    return bool(_SPAN_ID.fullmatch(span_id))


def stored_chars(session: Session, run_id: str) -> int:
    """Characters of stored payload of a run, summed in SQL without loading it: the JSON
    text of every event's attributes and span events, plus status messages. An upper
    bound of what ``agentflight.diff.stored_size`` counts once the run is loaded."""
    total = session.scalar(
        select(
            func.coalesce(
                func.sum(
                    func.length(cast(Event.attributes, Text))
                    + func.coalesce(func.length(cast(Event.span_events, Text)), 0)
                    + func.coalesce(func.length(Event.status_message), 0)
                ),
                0,
            )
        ).where(Event.run_id == run_id)
    )
    return int(total or 0)


def diff_stored_runs(
    session: Session,
    base_id: str,
    head_id: str,
    options: diff.DiffOptions,
    abandoned_before_ns: int | None = None,
) -> diff.RunDiff:
    """Diff two stored runs. Both limits are checked before any payload is loaded: span
    count from ``runs.event_count``, stored characters with one SQL sum per run (see
    :func:`stored_chars`). A run diffed with itself is answered from its payload-free
    span tree (:func:`agentflight.diff.same_run`), with only the span limit applied.

    Raises :class:`DiffRunNotFound` for a malformed or unknown id and
    :class:`agentflight.diff.DiffTooLarge` when a run is over a limit.
    """
    runs: dict[str, Run] = {}
    for side, run_id in (("base", base_id), ("head", head_id)):
        if not valid_run_id(run_id):
            raise DiffRunNotFound(f"{side} run not found")
        run = session.get(Run, run_id)
        if run is None:
            raise DiffRunNotFound(f"{side} run not found")
        runs[side] = run
    for side, run in runs.items():
        if run.event_count > options.max_spans:
            raise diff.DiffTooLarge(
                f"{side} run has {run.event_count:,} spans; the server's diff limit is "
                f"{options.max_spans:,} spans per run (AGENTFLIGHT_MAX_DIFF_SPANS)"
            )
    if base_id == head_id:
        return diff.same_run(_span_tree_doc(session, runs["base"], abandoned_before_ns))
    for side, run in runs.items():
        chars = stored_chars(session, run.id)
        if chars > options.max_chars:
            raise diff.DiffTooLarge(
                f"{side} run holds {chars:,} characters of stored JSON (attribute, span "
                f"event and status message text as stored, keys and quotes included); the "
                f"server's diff limit is {options.max_chars:,} characters per run "
                "(AGENTFLIGHT_MAX_DIFF_CHARS)"
            )
    docs = []
    for run in runs.values():
        detail = get_run(session, run.id, abandoned_before_ns=abandoned_before_ns)
        if detail is None:  # deleted in between
            raise DiffRunNotFound("run not found")
        docs.append(detail.model_dump())
    return diff.diff_runs(docs[0], docs[1], options)


def _span_tree_doc(session: Session, run: Run, abandoned_before_ns: int | None) -> dict[str, Any]:
    """A run document with only what :func:`agentflight.diff.same_run` reads: the run's
    status and ids, and each span's id, parent, kind, name and times (no attributes)."""
    rows = session.execute(
        select(
            Event.span_id,
            Event.parent_span_id,
            Event.kind,
            Event.name,
            Event.start_time_ns,
            Event.end_time_ns,
        ).where(Event.run_id == run.id)
    ).all()
    return {
        "id": run.id,
        "status": shown_status(run, abandoned_before_ns),
        "end_time_ns": run.end_time_ns,
        "start_time_ns": run.start_time_ns,
        "root_span_id": run.root_span_id,
        "events": [
            {
                "span_id": r.span_id,
                "parent_span_id": r.parent_span_id,
                "kind": r.kind,
                "name": r.name,
                "start_time_ns": r.start_time_ns,
                "end_time_ns": r.end_time_ns,
            }
            for r in rows
        ],
    }


def diff_stored_pair(
    session: Session,
    base_id: str,
    head_id: str,
    base_span_id: str | None,
    head_span_id: str | None,
    options: diff.DiffOptions,
) -> diff.Pair:
    """Compare one span of each run (or report one span added or removed), loading only
    those one or two events. Each span must belong to its run; otherwise, or for a
    malformed id, :class:`DiffRunNotFound`. No whole-run match and no run limits: two
    events are bounded by the ingest limits, and text diffs by ``options``."""
    if not valid_run_id(base_id) or not valid_run_id(head_id):
        raise DiffRunNotFound("run not found")
    if base_span_id is None and head_span_id is None:
        raise DiffRunNotFound("pair not found")
    same_span = base_id == head_id and base_span_id == head_span_id
    events: dict[str, dict[str, Any] | None] = {"base": None, "head": None}
    starts: dict[str, int | None] = {"base": None, "head": None}
    for side, run_id, span_id in (
        ("base", base_id, base_span_id),
        ("head", head_id, head_span_id),
    ):
        run = session.get(Run, run_id)
        if run is None:
            raise DiffRunNotFound(f"{side} run not found")
        starts[side] = run.start_time_ns
        if span_id is None:
            continue
        if not valid_span_id(span_id):
            raise DiffRunNotFound(f"{side} span not found")
        event = session.get(Event, (span_id, run_id))
        if event is None:
            raise DiffRunNotFound(f"{side} span not found in the {side} run")
        events[side] = event_out(event).model_dump()
    if same_span:  # a span with itself, as in diff.same_run: the same stored values
        doc = events["base"]
        assert doc is not None
        return diff.Pair(
            base_span_id,
            head_span_id,
            str(doc["kind"]),
            str(doc["name"]),
            "same",
            "same_run",
            duration_delta_ms=0.0 if doc.get("end_time_ns") else None,
            start_offset_delta_ms=0.0,
        )
    return diff.diff_pair(
        events["base"],
        events["head"],
        options,
        base_run_start=starts["base"],
        head_run_start=starts["head"],
    )
