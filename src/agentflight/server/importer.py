"""Import AgentFlight bundles (see :mod:`agentflight.bundle`) into the database.

Used by ``agentflight-server import`` (directly on the database) and ``POST /v1/import``.

The bundle is read twice:

1. **Validate**, writing nothing: the whole bundle is read with the size caps (decompressed
   bytes, line length, run count), its format, every run's ``content_sha256`` and the
   file's ``sha256`` checked, and each run checked against its own events (the run line
   must be what ingest would derive from them) and against the target's span limits. A
   bundle that fails here (truncated, corrupt, too large, a newer ``schema_version``) is
   refused and **nothing is written**. A run that fails here is refused alone.
2. **Import**, one transaction per run: the run's events get the target's redaction
   policy (reports merged with the bundle's ``agentflight.redacted``), ``remap`` rewrites
   run ids, and the run's ``content_sha256`` is computed from the result, so an import of
   the same bundle into a server with a policy compares like with like. Then, against the
   stored run of the same id: ``unchanged`` if equal, else ``--on-conflict`` decides. Run
   totals, event columns and the run's fields are recomputed from the events; nothing
   derived is taken from the bundle. A span id already stored under another run (not a
   copy of the same run) refuses the run. Before commit the stored copy is read back and
   its hash compared.

A run is committed only after the reader has checked its ``content_sha256`` (at the next
run line or the end record); pass 1 has already checked the file hash. Input that can't be
read twice (stdin, an HTTP body) is first copied to an owner-only unnamed temporary file
(see :func:`agentflight.server.export.spill_file`), bounded by the byte cap.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from pydantic import ValidationError
from sqlalchemy import delete, insert, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentflight import attributes as A
from agentflight import bundle, redaction
from agentflight.server import export, service
from agentflight.server.limits import span_problem
from agentflight.server.models import Event, Run
from agentflight.server.schemas import SpanIn
from agentflight.server.settings import Settings

ON_CONFLICT = ("skip-identical", "remap", "replace", "fail")
DEFAULT_ON_CONFLICT = "skip-identical"
REMAP_PREFIX = "agentflight-import:"

# Per-run outcomes. The first four mean the bundle's run is in the database.
IMPORTED = "imported"
UNCHANGED = "unchanged"  # already stored, identical (skipped)
REMAPPED = "remapped"  # imported under a new id (--on-conflict remap)
REPLACED = "replaced"  # the stored run was deleted and the bundle's copy stored
CONFLICT = "conflict"  # stored with different content (or exists, with fail): not written
REFUSED = "refused"  # breaks a rule or limit: not written
FAILED = "failed"  # the database refused it: not written
SKIPPED = "skipped"  # not processed (the import stopped, or --atomic rolled back)
OK_STATUSES = frozenset({IMPORTED, UNCHANGED, REMAPPED, REPLACED})

_COPY_CHUNK = 1024 * 1024
_SPAN_EVENT_KEYS = frozenset({"name", "time_ns", "attributes"})


class ImportRefused(Exception):
    """The bundle is refused as a whole, before anything is written."""

    def __init__(self, message: str, *, too_large: bool = False) -> None:
        super().__init__(message)
        self.too_large = too_large


@dataclass(frozen=True)
class ImportLimits:
    max_bytes: int  # decompressed bundle bytes
    max_line_bytes: int
    max_runs: int


@dataclass
class RunOutcome:
    run_id: str  # as in the bundle
    status: str = SKIPPED
    reason: str | None = None
    stored_id: str | None = None  # the id in this database (differs when remapped)
    events: int = 0
    content_sha256: str | None = None  # after the target policy (what is or would be stored)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "reason": self.reason,
            "stored_id": self.stored_id,
            "events": self.events,
            "content_sha256": self.content_sha256,
        }


@dataclass
class ImportReport:
    bundle_id: str
    on_conflict: str
    dry_run: bool
    runs: list[RunOutcome] = field(default_factory=list)
    error: str | None = None  # set when the import stopped part way

    @property
    def ok(self) -> bool:
        return self.error is None and all(r.status in OK_STATUSES for r in self.runs)

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in self.runs:
            out[r.status] = out.get(r.status, 0) + 1
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "bundle_id": self.bundle_id,
            "on_conflict": self.on_conflict,
            "dry_run": self.dry_run,
            "ok": self.ok,
            "counts": self.counts(),
            "error": self.error,
            "runs": [r.to_dict() for r in self.runs],
        }


# --- sources -------------------------------------------------------------------------------


class Source:
    """A bundle that can be read from the start more than once."""

    def open(self) -> contextlib.AbstractContextManager[IO[bytes]]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FileSource(Source):
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def open(self) -> contextlib.AbstractContextManager[IO[bytes]]:
        return self.path.open("rb")


class SpooledSource(Source):
    """A bundle copied to a :func:`export.spill_file` (owner-only, unnamed)."""

    def __init__(self, fh: IO[bytes]) -> None:
        self.fh = fh

    @classmethod
    def copy(cls, stream: IO[bytes], max_bytes: int) -> SpooledSource:
        """Copy ``stream`` (stdin) to a spill file, refusing more than ``max_bytes``."""
        fh = export.spill_file()
        size = 0
        try:
            while chunk := stream.read(_COPY_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise ImportRefused(_too_big(max_bytes), too_large=True)
                fh.write(chunk)
        except BaseException:
            fh.close()
            raise
        return cls(fh)

    def open(self) -> contextlib.AbstractContextManager[IO[bytes]]:
        self.fh.seek(0)
        return contextlib.nullcontext(self.fh)

    def close(self) -> None:
        self.fh.close()


def _too_big(max_bytes: int) -> str:
    return f"bundle is over the decompressed size cap of {max_bytes:,} bytes"


# --- ids, hashes, derived fields ---------------------------------------------------------------


def remapped_id(bundle_id: str, run_id: str) -> str:
    """The deterministic id a run gets with ``--on-conflict remap``."""
    return hashlib.sha256(f"{REMAP_PREFIX}{bundle_id}:{run_id}".encode()).hexdigest()[:32]


def stored_hash(session: Session, run_id: str) -> str | None:
    """``content_sha256`` of a stored run (as an export would write it), or ``None``."""
    run = session.get(Run, run_id)
    if run is None:
        return None
    h = bundle.ContentHash(export.run_row(run))
    for event in export.event_rows(session, run_id):
        h.add(event)
    return h.hexdigest()


def _event_kind(attributes: dict[str, Any]) -> str:
    return str(attributes.get(A.KIND, "span"))[:16]


def derive_run(run_id: str, root: dict[str, Any] | None) -> dict[str, Any]:
    """The run fields ingest derives from a run's root span (``service.ingest_spans``),
    except ``start_time_ns`` (see :func:`_start_ok`) and ``last_seen_ns``."""
    if root is None:
        return {
            "name": None,
            "status": "running",
            "root_span_id": None,
            "end_time_ns": None,
            "metadata": {},
            "dropped_spans": 0,
            "parent_run_id": None,
            "parent_span_id": None,
            "parent_source": None,
        }
    attrs = root["attributes"]
    kind = _event_kind(attrs)
    mapping = service.RUN_STATUS if kind == A.RUN else service._OTEL_RUN_STATUS
    meta = service._loads(attrs.get(A.RUN_METADATA, {}))
    dropped = service._as_int(attrs.get(A.RUN_DROPPED_SPANS)) or 0
    parent_run = service._as_id(attrs.get(A.RUN_PARENT_RUN_ID), service._RUN_ID)
    if parent_run == run_id:
        parent_run = None
    parent_span = service._as_id(attrs.get(A.RUN_PARENT_SPAN_ID), service._SPAN_ID)
    inferred = attrs.get(A.RUN_PARENT_SOURCE) == A.PARENT_INFERRED
    return {
        "name": str(attrs.get(A.RUN_NAME, root["name"]))[:255],
        "status": mapping.get(root["status"], "unknown") if root["end_time_ns"] else "running",
        "root_span_id": root["span_id"],
        "end_time_ns": root["end_time_ns"],
        "metadata": meta if isinstance(meta, dict) else {"value": meta},
        "dropped_spans": min(max(dropped, 0), 2**31 - 1),
        "parent_run_id": parent_run,
        "parent_span_id": parent_span if parent_run else None,
        "parent_source": (A.PARENT_INFERRED if inferred else A.PARENT_EXPLICIT)
        if parent_run
        else None,
    }


def _start_ok(start: int | None, root: dict[str, Any] | None, starts: set[int]) -> bool:
    """Whether ``start`` is a start time ingest could have stored: the root span's (or a
    span that started earlier and arrived after it), or without a root the earliest span."""
    if not starts:
        return start is None
    if root is None:
        return start == min(starts)
    return start == root["start_time_ns"] or (
        start is not None and start < root["start_time_ns"] and start in starts
    )


def _validation_reason(span_id: str, exc: ValidationError) -> str:
    where = "; ".join(
        f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')}"
        for e in exc.errors()[:3]
    )
    return f"span {span_id}: {where}"  # locations and messages only, never values


def _span_in(run_id: str, event: dict[str, Any]) -> SpanIn:
    return SpanIn(
        trace_id=run_id,
        span_id=event["span_id"],
        parent_span_id=event["parent_span_id"],
        name=event["name"],
        start_time_ns=event["start_time_ns"],
        end_time_ns=event["end_time_ns"],
        status=event["status"],
        status_message=event["status_message"],
        attributes=event["attributes"],
        events=event["span_events"],
    )


def _nul_path(value: Any, path: str) -> str | None:
    if isinstance(value, str):
        return path if "\x00" in value else None
    if isinstance(value, dict):
        for k, v in value.items():
            if "\x00" in k:
                return f"{path}[key]" if path else "an attribute key"
            found = _nul_path(v, f"{path}.{k}" if path else k)
            if found:
                return found
    if isinstance(value, list):
        for i, v in enumerate(value):
            found = _nul_path(v, f"{path}[{i}]")
            if found:
                return found
    return None


def _event_nul(event: dict[str, Any]) -> str | None:
    for key in ("name", "kind", "status_message"):
        if _nul_path(event[key], key):
            return key
    for key, value in event["attributes"].items():
        if "\x00" in key or _nul_path(value, key):
            return f"attribute {key[:255].replace(chr(0), '?')!r}"
    if _nul_path(event["span_events"], "span_events"):
        return "a span event"
    return None


# --- pass 1: validate ----------------------------------------------------------------------


@dataclass
class _Checked:
    run: dict[str, Any]  # the bundle's run line object
    event_count: int
    content_sha256: str
    problem: str | None = None


class _RunCheck:
    """Pass-1 checks of one run against its own events and the target's limits."""

    def __init__(self, run: dict[str, Any], settings: Settings) -> None:
        self.run, self.settings = run, settings
        self.root: dict[str, Any] | None = None
        self.starts: set[int] = set()
        self.spans: set[str] = set()
        self.problem: str | None = None

    def event(self, event: dict[str, Any]) -> None:
        if self.problem is not None:
            return
        run_id, span_id = self.run["id"], event["span_id"]
        if span_id in self.spans:
            self.problem = f"span {span_id} appears twice"
            return
        self.spans.add(span_id)
        self.starts.add(event["start_time_ns"])
        try:
            span = _span_in(run_id, event)
        except ValidationError as exc:
            self.problem = _validation_reason(span_id, exc)
            return
        limit = span_problem(span, self.settings)
        if limit is not None:
            self.problem = f"span {span_id}: {limit} (a limit of this server)"
            return
        for span_event in event["span_events"]:
            if not isinstance(span_event, dict) or set(span_event) != _SPAN_EVENT_KEYS:
                self.problem = f"span {span_id}: span events must have {sorted(_SPAN_EVENT_KEYS)}"
                return
        if event["kind"] != _event_kind(event["attributes"]):
            self.problem = f"span {span_id}: kind doesn't match its {A.KIND} attribute"
            return
        if span_id == self.run["root_span_id"]:
            self.root = event

    def finish(self) -> str | None:
        if self.problem is not None:
            return self.problem
        run = self.run
        if run["root_span_id"] is not None:
            if self.root is None:
                return f"root span {run['root_span_id']} isn't among its events"
            if self.root["kind"] != A.RUN and self.root["parent_span_id"] is not None:
                return f"root span {run['root_span_id']} is neither a run span nor a root"
        derived = derive_run(run["id"], self.root)
        for key, value in derived.items():
            if bundle.normalize(run[key]) != bundle.normalize(value):
                return f"the run line's {key} doesn't match its events"
        if not _start_ok(run["start_time_ns"], self.root, self.starts):
            return "the run line's start_time_ns doesn't match its events"
        return None


# --- the import ----------------------------------------------------------------------------


class Import:
    """One bundle import. :meth:`run` returns the report, or raises
    :class:`ImportRefused` (nothing written)."""

    def __init__(
        self,
        session_factory: Callable[[], Session],
        source: Source,
        *,
        settings: Settings,
        limits: ImportLimits,
        policy: redaction.Policy | None = None,
        on_conflict: str = DEFAULT_ON_CONFLICT,
        dry_run: bool = False,
        atomic: bool = False,
        now_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        if on_conflict not in ON_CONFLICT:
            raise ValueError(f"on_conflict must be one of {ON_CONFLICT}")
        self.sessions = session_factory
        self.source = source
        self.settings = settings
        self.limits = limits
        self.policy = policy
        self.on_conflict = on_conflict
        self.dry_run = dry_run
        self.atomic = atomic
        self.now_ns = now_ns

    def _read(self, raw: IO[bytes]) -> Iterator[bundle.Record]:
        return bundle.read(
            raw, max_bytes=self.limits.max_bytes, max_line_bytes=self.limits.max_line_bytes
        )

    # pass 1

    def validate(self) -> tuple[dict[str, Any], list[_Checked], str]:
        """Read and check the whole bundle: (header, runs, file sha256). Writes nothing."""
        header: dict[str, Any] = {}
        checked: list[_Checked] = []
        check: _RunCheck | None = None
        file_sha = ""
        try:
            with self.source.open() as raw:
                for record in self._read(raw):
                    doc = record.data
                    if record.type == "header":
                        header = doc
                    elif record.type == "run":
                        if check is not None:
                            checked[-1].problem = check.finish()
                        if len(checked) >= self.limits.max_runs:
                            raise ImportRefused(
                                f"bundle has more than {self.limits.max_runs:,} runs, the "
                                "import run cap",
                                too_large=True,
                            )
                        check = _RunCheck(doc["run"], self.settings)
                        checked.append(
                            _Checked(doc["run"], doc["event_count"], doc["content_sha256"])
                        )
                    elif record.type == "event":
                        assert check is not None
                        check.event(doc["event"])
                    else:
                        if check is not None:
                            checked[-1].problem = check.finish()
                        file_sha = doc["sha256"]
        except bundle.BundleTooLarge as exc:
            raise ImportRefused(str(exc), too_large=True) from exc
        except bundle.BundleError as exc:
            raise ImportRefused(str(exc)) from exc
        return header, checked, file_sha

    # pass 2

    def run(self) -> ImportReport:
        header, checked, file_sha = self.validate()
        bundle_id = header["bundle_id"]
        report = ImportReport(bundle_id, self.on_conflict, self.dry_run)
        report.runs = [RunOutcome(c.run["id"], events=c.event_count) for c in checked]
        id_map = (
            {c.run["id"]: remapped_id(bundle_id, c.run["id"]) for c in checked}
            if self.on_conflict == "remap"
            else {}
        )
        writer = _Writer(self, bundle_id, id_map)
        session = self.sessions()
        writer.postgres = session.get_bind().dialect.name == "postgresql"
        try:
            self._import(session, writer, checked, report, file_sha)
            if self.atomic and not self.dry_run:
                if report.ok:
                    session.commit()
                else:
                    session.rollback()
                    for outcome in report.runs:
                        if outcome.status in (IMPORTED, REMAPPED, REPLACED):
                            outcome.status = SKIPPED
                            outcome.reason = "rolled back (--atomic: not every run imported)"
        finally:
            session.rollback()
            session.close()
        return report

    def _import(
        self,
        session: Session,
        writer: _Writer,
        checked: list[_Checked],
        report: ImportReport,
        file_sha: str,
    ) -> None:
        index = -1
        pending: _PendingRun | None = None
        stop = False
        try:
            with self.source.open() as raw:
                for record in self._read(raw):
                    if record.type in ("run", "end") and pending is not None:
                        # the reader has checked the previous run's content_sha256 by now
                        stop = writer.finish(session, pending, report.runs[index])
                        pending = None
                        if stop:
                            break
                    if record.type == "run":
                        index += 1
                        expected = checked[index]
                        doc = record.data
                        if (
                            doc["run"]["id"] != expected.run["id"]
                            or doc["content_sha256"] != expected.content_sha256
                        ):
                            raise bundle.BundleError("the bundle changed while it was imported")
                        outcome = report.runs[index]
                        if expected.problem is not None:
                            outcome.status, outcome.reason = REFUSED, expected.problem
                            continue
                        pending = writer.start(doc["run"])
                    elif record.type == "event" and pending is not None:
                        writer.event(pending, record.data["event"])
                    elif record.type == "end" and record.data["sha256"] != file_sha:
                        raise bundle.BundleError("the bundle changed while it was imported")
        except (bundle.BundleError, ImportRefused) as exc:
            if not self.atomic:
                session.rollback()
            report.error = f"the import stopped: {exc}"
        finally:
            if pending is not None:
                pending.close()
        if stop:
            stopped_at = report.runs[index].run_id
            for outcome in report.runs[index + 1 :]:
                outcome.reason = f"not processed: the import stopped at run {stopped_at}"


@dataclass
class _PendingRun:
    """A run of pass 2 between its run line and the next record."""

    run: dict[str, Any]  # the bundle's run line object
    stored_id: str
    spool: export.Spool
    root: dict[str, Any] | None = None
    spans: list[str] = field(default_factory=list)
    marked: bool = False
    problem: str | None = None
    rejected: list[str] = field(default_factory=list)

    def close(self) -> None:
        self.spool.close()


class _Writer:
    def __init__(self, job: Import, bundle_id: str, id_map: dict[str, str]) -> None:
        self.job = job
        self.bundle_id = bundle_id
        self.id_map = id_map
        self.postgres = False

    def start(self, run: dict[str, Any]) -> _PendingRun:
        # a run's processed events are spooled (bounded: at most twice the bundle cap, as
        # markers can be longer than what they replace) between reading and writing
        cap = 2 * self.job.limits.max_bytes
        stored_id = self.id_map.get(run["id"], run["id"])
        return _PendingRun(run, stored_id, export.Spool(memory=export.SPOOL_MEMORY, cap=cap))

    def _provenance(self, pending: _PendingRun, attributes: dict[str, Any]) -> None:
        attributes[A.IMPORT_BUNDLE_ID] = self.bundle_id
        attributes[A.IMPORT_IMPORTED_AT] = self.job.now_ns()
        if pending.stored_id != pending.run["id"]:
            attributes.setdefault(A.IMPORT_ORIGINAL_RUN_ID, pending.run["id"])
        pending.marked = True

    def event(self, pending: _PendingRun, event: dict[str, Any]) -> None:
        if pending.problem is not None:
            return
        attributes = dict(event["attributes"])
        is_root = event["span_id"] == pending.run["root_span_id"]
        if is_root and self.id_map:
            for key in (A.RUN_PARENT_RUN_ID, A.REPLAY_SOURCE_RUN):
                value = attributes.get(key)
                if isinstance(value, str) and value in self.id_map:
                    attributes[key] = self.id_map[value]
        event = {**event, "attributes": attributes}
        if self.job.policy is not None:
            try:
                event = export.redact_event(
                    pending.run["id"], event, self.job.policy, self.job.settings.max_attribute_chars
                )
            except export.ExportError:
                pending.rejected.append(event["span_id"])
                return
        if is_root or (pending.run["root_span_id"] is None and not pending.marked):
            attributes = dict(event["attributes"])
            self._provenance(pending, attributes)
            event = {**event, "attributes": attributes}
        if is_root:
            pending.root = event
        if self.postgres:
            where = _event_nul(event)
            if where is not None:
                pending.problem = (
                    f"span {event['span_id']}: {where} contains a NUL character (\\u0000), "
                    "which Postgres can't store"
                )
                return
        pending.spans.append(event["span_id"])
        try:
            pending.spool.write(bundle.canonical(event) + b"\n")
        except export.ExportError:
            pending.problem = "the run is larger than the import spool cap"

    def _iter_events(self, pending: _PendingRun) -> Iterator[dict[str, Any]]:
        buffer = b""
        for chunk in pending.spool.chunks():
            buffer += chunk
            *lines, buffer = buffer.split(b"\n")
            for line in lines:
                yield json.loads(line)

    def _row(self, pending: _PendingRun) -> dict[str, Any]:
        run = pending.run
        derived = derive_run(pending.stored_id, pending.root)
        last_seen = run["last_seen_ns"]
        if last_seen is not None:
            last_seen = min(last_seen, self.job.now_ns())
        return {
            "id": pending.stored_id,
            **derived,
            "start_time_ns": run["start_time_ns"],
            "last_seen_ns": last_seen,
        }

    def finish(self, session: Session, pending: _PendingRun, outcome: RunOutcome) -> bool:
        """Decide and (unless a dry run) write one run. True to stop the import."""
        try:
            return self._finish(session, pending, outcome)
        finally:
            pending.close()
            if not self.job.atomic:
                session.rollback()  # end the run's transaction (a written run is committed)

    def _lineage(self, session: Session, run_id: str) -> str:
        run = session.get(Run, run_id)
        if run is not None and run.root_span_id:
            root = session.get(Event, (run.root_span_id, run_id))
            if root is not None:
                original = (root.attributes or {}).get(A.IMPORT_ORIGINAL_RUN_ID)
                if isinstance(original, str):
                    return original
        return run_id

    def _span_clash(
        self, session: Session, pending: _PendingRun, row: dict[str, Any]
    ) -> str | None:
        """A span id of this run stored under another run that isn't a copy of it."""
        mine = row["id"]  # this run's lineage: the run it is a copy of, or itself
        if pending.root is not None:
            original = pending.root["attributes"].get(A.IMPORT_ORIGINAL_RUN_ID)
            if isinstance(original, str):
                mine = original
        lineage: dict[str, str] = {}
        for chunk in service._chunks(pending.spans):
            clashes = session.execute(
                select(Event.span_id, Event.run_id).where(
                    Event.span_id.in_(chunk), Event.run_id != row["id"]
                )
            )
            for span_id, other in clashes:
                if other not in lineage:
                    lineage[other] = self._lineage(session, other)
                if lineage[other] != mine:
                    return (
                        f"span {span_id} is already stored under run {other}, which isn't "
                        "a copy of this run (span ids must not be reused across runs)"
                    )
        return None

    def _finish(self, session: Session, pending: _PendingRun, outcome: RunOutcome) -> bool:
        job = self.job
        outcome.stored_id = pending.stored_id
        if pending.rejected:
            spans = ", ".join(pending.rejected[:10])
            outcome.status = REFUSED
            outcome.reason = (
                f"the redaction policy (reject mode) rejected span(s) {spans}; a run is "
                "imported whole or not at all"
            )
            return False
        if pending.problem is not None:
            outcome.status, outcome.reason = REFUSED, pending.problem
            return False
        row = self._row(pending)
        h = bundle.ContentHash(row)
        for event in self._iter_events(pending):
            h.add(event)
        target = h.hexdigest()
        outcome.content_sha256 = target
        existing = stored_hash(session, row["id"])
        replace = False
        if existing is not None:
            if job.on_conflict == "fail":
                outcome.status = CONFLICT
                outcome.reason = f"run {row['id']} already exists (--on-conflict fail)"
                return True
            if existing == target:
                outcome.status = UNCHANGED
                outcome.reason = "already stored, identical"
                return False
            if job.on_conflict != "replace":
                stored = session.get(Run, row["id"])
                assert stored is not None
                outcome.status = CONFLICT
                outcome.reason = (
                    f"run {row['id']} is stored with different content (stored "
                    f"content_sha256 {existing}, status {stored.status}, last_seen_ns "
                    f"{stored.last_seen_ns}, {stored.event_count} events; the bundle's: "
                    f"{target}, status {row['status']}, last_seen_ns {row['last_seen_ns']}, "
                    f"{len(pending.spans)} events)"
                )
                return False
            replace = True
        clash = self._span_clash(session, pending, row)
        if clash is not None:
            outcome.status, outcome.reason = REFUSED, clash
            return False
        if replace:
            status = REPLACED
        elif pending.stored_id != pending.run["id"]:
            status = REMAPPED
        else:
            status = IMPORTED
        if job.dry_run:
            outcome.status = status
            outcome.reason = "dry run: nothing written"
            return False
        try:
            if replace:
                session.execute(delete(Event).where(Event.run_id == row["id"]))
                session.execute(delete(Run).where(Run.id == row["id"]))
            session.add(
                Run(
                    id=row["id"],
                    name=row["name"],
                    status=row["status"],
                    root_span_id=row["root_span_id"],
                    start_time_ns=row["start_time_ns"],
                    end_time_ns=row["end_time_ns"],
                    metadata_=row["metadata"],
                    last_seen_ns=row["last_seen_ns"],
                    dropped_spans=row["dropped_spans"],
                    parent_run_id=row["parent_run_id"],
                    parent_span_id=row["parent_span_id"],
                    parent_source=row["parent_source"],
                )
            )
            session.flush()
            rows: list[dict[str, Any]] = []
            for event in self._iter_events(pending):
                rows.append(
                    {
                        **event,
                        "run_id": row["id"],
                        **service.extract_columns(event["kind"], event["attributes"]),
                    }
                )
                if len(rows) >= service._CHUNK:
                    session.execute(insert(Event), rows)
                    rows = []
            if rows:
                session.execute(insert(Event), rows)
            session.flush()
            service.recompute_totals(session, [row["id"]])
            session.flush()
            # read the stored copy back and compare before committing
            if stored_hash(session, row["id"]) != target:
                raise _Mismatch()
            if not job.atomic:
                session.commit()
        except _Mismatch:
            session.rollback()
            outcome.status = FAILED
            outcome.reason = "the stored copy didn't match the bundle (rolled back)"
            return job.atomic
        except SQLAlchemyError as exc:
            session.rollback()
            orig = getattr(exc, "orig", None) or exc
            outcome.status = FAILED
            outcome.reason = f"the database refused it ({type(orig).__name__}); rolled back"
            return job.atomic
        outcome.status = status
        return False


class _Mismatch(Exception):
    pass


def import_bundle(
    session_factory: Callable[[], Session],
    source: Source,
    *,
    settings: Settings,
    limits: ImportLimits,
    policy: redaction.Policy | None = None,
    on_conflict: str = DEFAULT_ON_CONFLICT,
    dry_run: bool = False,
    atomic: bool = False,
) -> ImportReport:
    job = Import(
        session_factory,
        source,
        settings=settings,
        limits=limits,
        policy=policy,
        on_conflict=on_conflict,
        dry_run=dry_run,
        atomic=atomic,
    )
    return job.run()
