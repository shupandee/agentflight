"""Export stored runs as an AgentFlight bundle (see :mod:`agentflight.bundle`).

Used by ``agentflight-server export`` (directly on the database) and by
``GET /v1/runs/{id}/export`` and ``GET /v1/export``. Events are read in chunks
(``yield_per``), so memory is bounded by a chunk, not by a run or the bundle. Each run is
read twice: once to count and hash its events (the run line, which comes first, carries
``event_count`` and ``content_sha256``), then to write them.

Values are exported as stored. A redaction policy is applied only when asked for, to the
exported copy (the database is never changed); its report is merged into each event's
existing ``agentflight.redacted`` map, and the header records the policy's rule names and
file hash (never its patterns).
"""

from __future__ import annotations

import hashlib
import io
import os
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from sqlalchemy import func, inspect, select, text
from sqlalchemy.orm import Session

from agentflight import __version__, bundle, redaction
from agentflight import attributes as A
from agentflight.server import service
from agentflight.server.models import Event, Run
from agentflight.server.settings import DEFAULT_MAX_EXPORT_SPOOL_BYTES

DEFAULT_CHUNK = 500
SPOOL_MEMORY = 8 * 1024 * 1024  # a run's event lines kept in memory before a temp file
# The largest run (its event lines, uncompressed) an export spools; a larger run stops the
# export. The spool holds stored (possibly unredacted) values, so it is bounded.
DEFAULT_MAX_SPOOL_BYTES = DEFAULT_MAX_EXPORT_SPOOL_BYTES


class ExportError(Exception):
    """The export can't be made (the message says why); nothing more is written."""


class RunNotFound(ExportError, LookupError):
    pass


class TooManyRuns(ExportError):
    """More runs would be exported than the cap allows. ``matched`` is how many runs the
    filters matched (``None`` for explicit run ids, which aren't capped), ``linked`` how
    many linked runs were added (``None`` if the filters alone were already over)."""

    def __init__(self, matched: int | None, linked: int | None, cap: int) -> None:
        self.matched, self.linked, self.cap = matched, linked, cap
        self.total = (matched or 0) + (linked or 0)
        super().__init__(self.describe())

    def describe(self, cap: str | None = None) -> str:
        if self.matched is None:
            what = f"the linked runs come to {self.linked:,}"
        elif self.linked is None:
            what = f"{self.matched:,} runs match"
        else:
            what = (
                f"{self.matched:,} runs match and {self.linked:,} linked runs were added "
                f"({self.total:,} in all)"
            )
        return f"{what}, more than {cap or f'the cap of {self.cap:,} runs'}"


@dataclass(frozen=True)
class ExportPolicy:
    """A redaction policy to apply to the exported copy, and what the header says of it."""

    policy: redaction.Policy
    sha256: str  # of the policy file's bytes

    @classmethod
    def from_file(cls, path: str | Path, *, on_error: str = "redact") -> ExportPolicy:
        policy = redaction.Policy.from_file(path, on_error=on_error)
        return cls(policy, hashlib.sha256(Path(path).read_bytes()).hexdigest())

    def header(self) -> dict[str, Any]:
        return {"rules": [rule.name for rule in self.policy.rules], "sha256": self.sha256}


def db_revision(session: Session) -> str | None:
    """The database's alembic revision, or ``None`` if it was never migrated."""
    connection = session.connection()
    if not inspect(connection).has_table("alembic_version"):
        return None
    return connection.execute(text("SELECT version_num FROM alembic_version")).scalar()


def head_revision() -> str:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", "agentflight.server:migrations")
    head = ScriptDirectory.from_config(cfg).get_current_head()
    assert head is not None
    return head


# --- selection ---------------------------------------------------------------------------


def select_runs(
    session: Session,
    run_ids: Sequence[str] = (),
    *,
    filters: service.RunFilters | None = None,
    limit: int | None = None,
    offset: int = 0,
    with_children: bool = False,
    with_replay_source: bool = False,
    abandoned_before_ns: int | None = None,
    max_runs: int | None = None,
) -> list[str]:
    """Run ids to export, in order: the given ids (each must exist, else
    :class:`RunNotFound`), or the runs matching ``filters`` (newest first, ``limit`` and
    ``offset`` applied), then, if asked, linked runs: sub-agent runs (following
    ``parent_run_id`` down) and replay sources (``agentflight.replay.source_run`` on a run
    span), repeated until nothing new is found. Linked runs not in the database are left
    out (the link stays as a dangling id).

    With ``max_runs``, raises :class:`TooManyRuns` when the runs matched by ``filters``
    plus the linked runs added are more than that, or (explicit ids, which aren't capped)
    when the linked runs added alone are. The filter count is checked first, in SQL."""
    if run_ids:
        selected = list(dict.fromkeys(run_ids))
        bad = [r for r in selected if not service.valid_run_id(r)]
        if bad:
            raise RunNotFound(f"run {bad[0]!r} not found (not a run id)")
        found: set[str] = set()
        for chunk in service._chunks(selected):
            found.update(session.scalars(select(Run.id).where(Run.id.in_(chunk))))
        missing = [r for r in selected if r not in found]
        if missing:
            raise RunNotFound(f"run {missing[0]} not found")
    else:
        if max_runs is not None and limit is None:
            count_query = service._filtered(
                select(func.count()).select_from(Run),
                filters or service.RunFilters(),
                abandoned_before_ns,
            )
            matched = session.scalar(count_query) or 0
            if matched > max_runs:
                raise TooManyRuns(matched, None, max_runs)
        query = service._filtered(
            select(Run.id), filters or service.RunFilters(), abandoned_before_ns
        ).order_by(Run.start_time_ns.desc(), Run.id)
        if limit is not None:
            query = query.limit(limit)
        selected = list(session.scalars(query.offset(offset)))
    if with_children or with_replay_source:
        own = len(selected)
        selected = with_linked(
            session, selected, children=with_children, sources=with_replay_source
        )
        linked = len(selected) - own
        if max_runs is not None:
            if run_ids and linked > max_runs:
                raise TooManyRuns(None, linked, max_runs)
            if not run_ids and len(selected) > max_runs:
                raise TooManyRuns(own, linked, max_runs)
    return selected


def with_linked(session: Session, ids: list[str], *, children: bool, sources: bool) -> list[str]:
    """``ids`` followed by the runs linked to them (see :func:`select_runs`), cycle-safe."""
    seen = dict.fromkeys(ids)
    frontier = list(ids)
    while frontier:
        found: list[str] = []
        for chunk in service._chunks(frontier):
            if children:
                found += session.scalars(
                    select(Run.id)
                    .where(Run.parent_run_id.in_(chunk))
                    .order_by(Run.start_time_ns, Run.id)
                )
            if sources:
                source = Event.attributes[A.REPLAY_SOURCE_RUN].as_string()
                candidates = [
                    s
                    for s in session.scalars(
                        select(source)
                        .join(Run, (Run.id == Event.run_id) & (Run.root_span_id == Event.span_id))
                        .where(Run.id.in_(chunk), source.is_not(None))
                    )
                    if isinstance(s, str) and service.valid_run_id(s)
                ]
                if candidates:
                    found += session.scalars(select(Run.id).where(Run.id.in_(candidates)))
        frontier = [r for r in dict.fromkeys(found) if r not in seen]
        seen.update(dict.fromkeys(frontier))
    return list(seen)


# --- rows ----------------------------------------------------------------------------------


def run_row(run: Run) -> dict[str, Any]:
    return {
        "id": run.id,
        "name": run.name,
        "status": run.status,
        "root_span_id": run.root_span_id,
        "start_time_ns": run.start_time_ns,
        "end_time_ns": run.end_time_ns,
        "metadata": run.metadata_ if run.metadata_ is not None else {},
        "last_seen_ns": run.last_seen_ns,
        "dropped_spans": run.dropped_spans,
        "parent_run_id": run.parent_run_id,
        "parent_span_id": run.parent_span_id,
        "parent_source": run.parent_source,
    }


_EVENT_COLUMNS = tuple(getattr(Event, key) for key in bundle.EVENT_KEYS)


def event_rows(
    session: Session, run_id: str, chunk: int = DEFAULT_CHUNK
) -> Iterator[dict[str, Any]]:
    """A run's stored events in ``(start_time_ns, span_id)`` order, ``chunk`` rows at a
    time (a server-side cursor on Postgres)."""
    query = (
        select(*_EVENT_COLUMNS)
        .where(Event.run_id == run_id)
        .order_by(Event.start_time_ns, Event.span_id)
        .execution_options(yield_per=chunk)
    )
    for row in session.execute(query):
        event = dict(zip(bundle.EVENT_KEYS, row, strict=True))
        if event["attributes"] is None:
            event["attributes"] = {}
        if event["span_events"] is None:
            event["span_events"] = []
        yield event


def redact_event(
    run_id: str, event: dict[str, Any], policy: redaction.Policy, max_chars: int | None
) -> dict[str, Any]:
    """``event`` with ``policy`` applied and the redaction maps merged (a new dict)."""
    result = redaction.redact_span_parts(
        policy,
        event["attributes"],
        [
            (e.get("name", ""), e.get("time_ns", 0), e.get("attributes") or {})
            for e in event["span_events"]
        ],
        event["status_message"],
        max_chars=max_chars,
    )
    if result.error is not None:
        raise ExportError(
            f"run {run_id} span {event['span_id']}: {result.error}; the export stopped "
            "(the redaction policy is in reject mode)"
        )
    attributes = dict(result.attributes)
    merged = redaction.merge_reports(
        event["attributes"].get(redaction.REDACTED), attributes.get(redaction.REDACTED)
    )
    attributes.pop(redaction.REDACTED, None)
    if merged is not None:
        attributes[redaction.REDACTED] = merged
    return {
        **event,
        "attributes": attributes,
        "span_events": result.events,
        "status_message": result.status_message,
    }


# --- the spool -----------------------------------------------------------------------------


def spill_file() -> IO[bytes]:
    """A temporary file for a spool that outgrew memory: created owner-only (0600) in the
    temp directory (``TMPDIR``) and, on POSIX, without a name (``O_TMPFILE``, or unlinked
    as soon as it is created), so it disappears when closed or when the process dies,
    crash included, and no other user or process can open it by path."""
    fh = tempfile.TemporaryFile()  # noqa: SIM115 (closed by the Spool)
    if hasattr(os, "fchmod"):
        os.fchmod(fh.fileno(), 0o600)
    return fh


class Spool:
    """A run's event lines between its read transaction and sending them: in memory up to
    ``memory`` bytes, then in a :func:`spill_file`; never more than ``cap`` bytes (else
    :class:`ExportError`). Closed (the file removed) when the run is sent or the export
    stops, by the ``with`` block."""

    def __init__(self, *, memory: int, cap: int) -> None:
        self.memory, self.cap = memory, cap
        self.size = 0
        self._buffer: io.BytesIO | None = io.BytesIO()
        self.file: IO[bytes] | None = None

    def write(self, data: bytes) -> None:
        if self.size + len(data) > self.cap:
            raise ExportError(
                f"a run's event lines are larger than the export spool cap ({self.cap:,} "
                "bytes; AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES, or --max-spool-bytes on the CLI)"
            )
        self.size += len(data)
        if self.file is None and self.size > self.memory:
            self.file = spill_file()
            assert self._buffer is not None
            self.file.write(self._buffer.getbuffer())
            self._buffer = None
        (self.file or self._buffer).write(data)  # type: ignore[union-attr]

    def chunks(self, size: int = 64 * 1024) -> Iterator[bytes]:
        source = self.file or self._buffer
        assert source is not None
        source.seek(0)
        while chunk := source.read(size):
            yield chunk

    def close(self) -> None:
        if self.file is not None:
            self.file.close()
        self._buffer = None

    def __enter__(self) -> Spool:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --- the bundle ----------------------------------------------------------------------------


class Export:
    """Iterating yields the bundle's bytes, line by line (uncompressed).

    Each run is read in its own read transaction (see :meth:`_begin_run`), so the count
    and hash on its run line match the events written even while the server records. The
    session must not have uncommitted changes; it is committed between runs.
    """

    def __init__(
        self,
        session: Session,
        run_ids: Sequence[str],
        *,
        policy: ExportPolicy | None = None,
        max_chars: int | None = None,
        chunk: int = DEFAULT_CHUNK,
        bundle_id: str | None = None,
        max_spool_bytes: int = DEFAULT_MAX_SPOOL_BYTES,
    ) -> None:
        self.session = session
        self.run_ids = list(run_ids)
        self.policy = policy
        self.max_chars = max_chars
        self.chunk = chunk
        self.bundle_id = bundle_id or str(uuid.uuid4())
        self.max_spool_bytes = max_spool_bytes
        self.encoder = bundle.Encoder()
        self.sha256: str | None = None

    def _events(self, run_id: str) -> Iterator[dict[str, Any]]:
        for event in event_rows(self.session, run_id, self.chunk):
            if self.policy is not None:
                event = redact_event(run_id, event, self.policy.policy, self.max_chars)
            yield event

    def _begin_run(self) -> None:
        """End any open transaction and start this run's read transaction: REPEATABLE READ
        on Postgres, an explicit (deferred) ``BEGIN`` on SQLite, so both passes over the
        run see the same data."""
        session = self.session
        session.commit()
        if session.get_bind().dialect.name == "postgresql":
            session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        elif session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN")

    def __iter__(self) -> Iterator[bytes]:
        session = self.session
        yield self.encoder.header(
            bundle_id=self.bundle_id,
            exported_at_ns=time.time_ns(),
            agentflight_version=__version__,
            dialect=session.get_bind().dialect.name,
            db_revision=db_revision(session),
            export_policy=self.policy.header() if self.policy else None,
        )
        for run_id in self.run_ids:
            # One read transaction per run, held only while the run is read from the
            # database: its event lines go to a spool (memory up to SPOOL_MEMORY, then an
            # unnamed owner-only temporary file, at most max_spool_bytes) and are sent
            # after the transaction ends, so a slow client or disk never keeps a
            # transaction open.
            with Spool(memory=SPOOL_MEMORY, cap=self.max_spool_bytes) as spool:
                self._begin_run()
                try:
                    run_line = self._read_run(run_id, spool)
                except bundle.BundleError as exc:
                    # a stored value a bundle can't carry (nested deeper than
                    # bundle.MAX_LINE_DEPTH, stored before ingest checked depth)
                    raise ExportError(f"run {run_id} can't be exported: {exc}") from exc
                finally:
                    session.commit()
                yield run_line
                yield from spool.chunks()
        end = self.encoder.end()
        self.sha256 = self.encoder.sha256
        yield end

    def _read_run(self, run_id: str, spool: Spool) -> bytes:
        run = self.session.get(Run, run_id)
        if run is None:  # deleted since it was selected
            raise ExportError(f"run {run_id} was deleted during the export")
        row = run_row(run)
        self.session.expunge(run)
        first = bundle.ContentHash(row)
        for event in self._events(run_id):
            first.add(event)
        digest = first.hexdigest()
        run_line = self.encoder.run(row, event_count=first.events, content_sha256=digest)
        second = bundle.ContentHash(row)
        for event in self._events(run_id):
            second.add(event)
            if second.events > first.events:
                break
            spool.write(self.encoder.event(run_id, event))
        if second.events != first.events or second.hexdigest() != digest:
            # Not expected inside one read transaction; kept as a safety net.
            raise ExportError(f"run {run_id} changed during export, retry")
        return run_line
