"""AgentFlight bundles: a versioned JSONL file of stored runs and their events.

A bundle is what ``agentflight-server export`` writes and (from 0.4) ``import`` reads. One
JSON object per line, UTF-8, ``\\n`` line endings, optionally gzipped::

    {"type":"header","format":"agentflight-bundle","schema_version":1,"bundle_id":...}
    {"type":"run","run":{...},"event_count":N,"content_sha256":"..."}
    {"type":"event","run_id":"...","event":{...}}          (N lines, in time order)
    ...
    {"type":"end","runs":R,"events":E,"sha256":"<hex of all preceding bytes>"}

Values are the *stored* form (payload attributes as JSON strings, redaction and truncation
info intact). Derived data (event columns such as ``model`` and run totals) is left out;
an importer recomputes it.

``content_sha256`` is a sha256 over the canonical JSON (sorted keys, no spaces, integral
floats written as integers) of the run object without ``last_seen_ns``, then of each
event with the import provenance attributes (:data:`HASH_IGNORED_ATTRIBUTES`) left
out, one per line, in
``(start_time_ns, span_id)`` order. It is the same for a run stored in SQLite or Postgres
(JSONB doesn't keep key order, hence the sorting, and keeps numbers as exact decimals,
hence the float normalization).

The format is unstable until AgentFlight 0.4.0: ``schema_version`` 1 may still change
before that release.

Checksums detect corruption and truncation, not tampering: anyone who can edit a bundle
can recompute them. This module is pure (no database): an encoder that turns records into
bytes and a validating streaming reader.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import IO, Any, cast

from agentflight import jsonsafe

FORMAT = "agentflight-bundle"
SCHEMA_VERSION = 1
MEDIA_TYPE = "application/x-ndjson"
SUFFIX = ".afb.jsonl"
HASH_IGNORED_ATTRIBUTES = frozenset(
    {
        "agentflight.import.bundle_id",
        "agentflight.import.imported_at_ns",
        "agentflight.import.original_run_id",
        "agentflight.import.original_parent_run_id",
        "agentflight.import.original_replay_source_run",
    }
)
"""The provenance attributes an importer writes (``agentflight.attributes.IMPORT_*``);
never part of ``content_sha256``. Only these exact keys, not the ``agentflight.import.``
prefix: any other attribute counts."""

HEADER_KEYS = frozenset(
    {
        "type",
        "format",
        "schema_version",
        "bundle_id",
        "exported_at_ns",
        "agentflight_version",
        "source",
        "redaction",
    }
)
RUN_KEYS = (
    "id",
    "name",
    "status",
    "root_span_id",
    "start_time_ns",
    "end_time_ns",
    "metadata",
    "last_seen_ns",
    "dropped_spans",
    "parent_run_id",
    "parent_span_id",
    "parent_source",
)
EVENT_KEYS = (
    "span_id",
    "parent_span_id",
    "kind",
    "name",
    "status",
    "status_message",
    "start_time_ns",
    "end_time_ns",
    "attributes",
    "span_events",
)
_LINE_KEYS = {
    "run": frozenset({"type", "run", "event_count", "content_sha256"}),
    "event": frozenset({"type", "run_id", "event"}),
    "end": frozenset({"type", "runs", "events", "sha256"}),
}
_RUN_ID = re.compile(r"[0-9a-f]{32}")
_SPAN_ID = re.compile(r"[0-9a-f]{16}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GZIP_MAGIC = b"\x1f\x8b"


_SURROGATE = (
    "a string holds a lone UTF-16 surrogate (a \\ud800-\\udfff escape without its pair), "
    "which isn't valid Unicode"
)


class BundleError(ValueError):
    """The bundle is malformed, truncated, corrupt, or from a newer AgentFlight."""


class BundleTooLarge(BundleError):
    """A size cap was hit while reading (which cap, and its value, are in the message)."""


def _number(value: float) -> int | float:
    if not math.isfinite(value):
        raise BundleError(f"{value!r} can't be hashed: NaN and Infinity aren't JSON numbers")
    if value.is_integer():
        # The integer the float's shortest decimal form denotes (1e20 -> 10**20, 1e300 ->
        # 10**300), which is what Postgres JSONB keeps and gives back; -0.0 becomes 0.
        return int(Decimal(repr(value)))
    return value


MAX_LINE_DEPTH = 128
"""Deepest nesting of objects and arrays in one bundle line. An attribute value may nest
:data:`agentflight.jsonsafe.MAX_DEPTH` (100) levels at ingest, and a line wraps it in at
most five more (line, event, span_events, span event, attributes)."""


def normalize(value: Any, _depth: int = 0) -> Any:
    """``value`` with every integral float written as an integer (``-0.0`` as ``0``).

    Postgres stores JSON numbers as exact decimals, so a float such as ``1e20`` or ``2.0``
    can come back as an integer, while SQLite gives back the float. Hashing the integer on
    both sides keeps ``content_sha256`` the same. NaN and Infinity raise
    :class:`BundleError`, and so does a value nested deeper than :data:`MAX_LINE_DEPTH`
    (checked explicitly, never left to ``RecursionError``)."""
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, (dict, list)):
        if _depth >= MAX_LINE_DEPTH:
            raise BundleError(f"a value is nested more than {MAX_LINE_DEPTH} levels deep")
        if isinstance(value, dict):
            return {k: normalize(v, _depth + 1) for k, v in value.items()}
        return [normalize(v, _depth + 1) for v in value]
    return value


def canonical(value: Any) -> bytes:
    """Canonical JSON bytes: sorted keys, no spaces, characters (not ``\\u`` escapes),
    numbers normalized (:func:`normalize`)."""
    text = json.dumps(
        normalize(value),
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    try:
        return text.encode()
    except UnicodeEncodeError as exc:
        raise BundleError(_SURROGATE) from exc


def _line(value: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
        + b"\n"
    )


def _hashed_run(run: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in run.items() if k != "last_seen_ns"}


def _hashed_event(event: Mapping[str, Any]) -> dict[str, Any]:
    attrs = event.get("attributes")
    if isinstance(attrs, dict) and not HASH_IGNORED_ATTRIBUTES.isdisjoint(attrs):
        event = {
            **event,
            "attributes": {k: v for k, v in attrs.items() if k not in HASH_IGNORED_ATTRIBUTES},
        }
    return dict(event)


class ContentHash:
    """Incremental ``content_sha256`` of one run: feed the run, then its events in order."""

    def __init__(self, run: Mapping[str, Any]) -> None:
        self._h = hashlib.sha256(canonical(_hashed_run(run)) + b"\n")
        self.events = 0

    def add(self, event: Mapping[str, Any]) -> None:
        self._h.update(canonical(_hashed_event(event)) + b"\n")
        self.events += 1

    def hexdigest(self) -> str:
        return self._h.hexdigest()


def content_sha256(run: Mapping[str, Any], events: Iterable[Mapping[str, Any]]) -> str:
    """``content_sha256`` of a run and its events (already in ``(start_time_ns, span_id)``
    order)."""
    h = ContentHash(run)
    for event in events:
        h.add(event)
    return h.hexdigest()


def event_order(event: Mapping[str, Any]) -> tuple[int, str]:
    return (int(event["start_time_ns"]), str(event["span_id"]))


@dataclass
class Encoder:
    """Turns bundle records into bytes, keeping the whole-file hash and the counts.

    Call :meth:`header` once, then :meth:`run` followed by that run's :meth:`event` lines,
    and finally :meth:`end`. Each returns the bytes to write (uncompressed)."""

    runs: int = 0
    events: int = 0
    _sha: Any = field(default_factory=hashlib.sha256)
    _pending: int = 0  # events still owed to the current run
    sha256: str | None = None  # set by end(): the whole-file hash

    def _emit(self, value: Mapping[str, Any]) -> bytes:
        data = _line(value)
        self._sha.update(data)
        return data

    def header(
        self,
        *,
        bundle_id: str,
        exported_at_ns: int,
        agentflight_version: str,
        dialect: str,
        db_revision: str | None,
        export_policy: Mapping[str, Any] | None = None,
    ) -> bytes:
        return self._emit(
            {
                "type": "header",
                "format": FORMAT,
                "schema_version": SCHEMA_VERSION,
                "bundle_id": bundle_id,
                "exported_at_ns": exported_at_ns,
                "agentflight_version": agentflight_version,
                "source": {"dialect": dialect, "db_revision": db_revision},
                "redaction": {"export_policy": dict(export_policy) if export_policy else None},
            }
        )

    def run(self, run: Mapping[str, Any], *, event_count: int, content_sha256: str) -> bytes:
        if self._pending:
            raise BundleError(f"{self._pending} events of the previous run were not written")
        if set(run) != set(RUN_KEYS):
            raise BundleError(f"run keys must be {list(RUN_KEYS)}")
        self.runs += 1
        self._pending = event_count
        return self._emit(
            {
                "type": "run",
                "run": dict(run),
                "event_count": event_count,
                "content_sha256": content_sha256,
            }
        )

    def event(self, run_id: str, event: Mapping[str, Any]) -> bytes:
        if self._pending <= 0:
            raise BundleError("more events than the run line's event_count")
        if set(event) != set(EVENT_KEYS):
            raise BundleError(f"event keys must be {list(EVENT_KEYS)}")
        self._pending -= 1
        self.events += 1
        return self._emit({"type": "event", "run_id": run_id, "event": dict(event)})

    def end(self) -> bytes:
        if self._pending:
            raise BundleError(f"{self._pending} events of the last run were not written")
        # Not hashed: the trailer holds the hash of everything before it.
        self.sha256 = self._sha.hexdigest()
        return _line(
            {"type": "end", "runs": self.runs, "events": self.events, "sha256": self.sha256}
        )


# --- reading -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Record:
    """One validated line: ``type`` is ``header``, ``run``, ``event`` or ``end``."""

    type: str
    data: dict[str, Any]


def open_input(raw: IO[bytes]) -> IO[bytes]:
    """``raw`` itself, or a gzip reader over it when it starts with the gzip magic bytes."""
    buffered: Any = raw if hasattr(raw, "peek") else io.BufferedReader(cast(Any, raw))
    if buffered.peek(2)[:2] == _GZIP_MAGIC:
        return cast(IO[bytes], gzip.GzipFile(fileobj=buffered, mode="rb"))
    return cast(IO[bytes], buffered)


def _lines(stream: IO[bytes], max_bytes: int | None, max_line_bytes: int | None) -> Iterator[bytes]:
    total = 0
    while True:
        limit = -1 if max_line_bytes is None else max_line_bytes + 1
        try:
            line = stream.readline(limit)
        except (OSError, EOFError) as exc:  # bad gzip data, truncated gzip stream
            raise BundleError(f"can't read the bundle: {exc}") from exc
        if not line:
            return
        total += len(line)
        if max_bytes is not None and total > max_bytes:
            raise BundleTooLarge(f"bundle is over the decompressed size cap of {max_bytes:,} bytes")
        if max_line_bytes is not None and len(line) > max_line_bytes:
            raise BundleTooLarge(f"a bundle line is over the line cap of {max_line_bytes:,} bytes")
        if not line.endswith(b"\n"):
            raise BundleError("bundle has no end record (the last line is incomplete)")
        yield line


def _check(cond: bool, message: str) -> None:
    if not cond:
        raise BundleError(message)


def _is_int(value: Any, *, nullable: bool = False) -> bool:
    if value is None:
        return nullable
    return isinstance(value, int) and not isinstance(value, bool)


def _is_str(value: Any, *, nullable: bool = False) -> bool:
    return (value is None and nullable) or isinstance(value, str)


def _check_header(doc: dict[str, Any]) -> None:
    _check(doc.get("format") == FORMAT, f"not an AgentFlight bundle (format must be {FORMAT!r})")
    version = doc.get("schema_version")
    if not isinstance(version, int) or isinstance(version, bool):
        raise BundleError("header schema_version must be an integer")
    if version > SCHEMA_VERSION:
        raise BundleError(
            f"bundle schema_version {version} is newer than this AgentFlight reads "
            f"({SCHEMA_VERSION}); upgrade agentflight"
        )
    _check(version == SCHEMA_VERSION, f"unsupported bundle schema_version {version}")
    unknown = set(doc) - HEADER_KEYS
    _check(not unknown, f"unknown header keys: {sorted(unknown)}")
    missing = HEADER_KEYS - set(doc)
    _check(not missing, f"header is missing {sorted(missing)}")
    _check(
        _is_str(doc["bundle_id"]) and bool(doc["bundle_id"]), "header bundle_id must be a string"
    )
    _check(_is_int(doc["exported_at_ns"]), "header exported_at_ns must be an integer")
    source, red = doc["source"], doc["redaction"]
    _check(
        isinstance(source, dict) and set(source) == {"dialect", "db_revision"},
        "header source must have dialect and db_revision",
    )
    _check(
        isinstance(red, dict) and set(red) == {"export_policy"},
        "header redaction must have export_policy",
    )
    policy = red["export_policy"]
    _check(
        policy is None or (isinstance(policy, dict) and set(policy) == {"rules", "sha256"}),
        "header export_policy must be null or have rules and sha256",
    )


def _check_run(run: Any) -> None:
    _check(isinstance(run, dict), "run must be an object")
    unknown = set(run) - set(RUN_KEYS)
    _check(not unknown, f"unknown run keys: {sorted(unknown)}")
    missing = set(RUN_KEYS) - set(run)
    _check(not missing, f"run is missing {sorted(missing)}")
    _check(isinstance(run["id"], str) and bool(_RUN_ID.fullmatch(run["id"])), "bad run id")
    _check(_is_str(run["status"]), f"run {run['id']}: status must be a string")
    _check(_is_str(run["name"], nullable=True), f"run {run['id']}: name must be a string")
    _check(isinstance(run["metadata"], dict), f"run {run['id']}: metadata must be an object")
    for key in ("start_time_ns", "end_time_ns", "last_seen_ns"):
        _check(_is_int(run[key], nullable=True), f"run {run['id']}: {key} must be an integer")
    _check(_is_int(run["dropped_spans"]), f"run {run['id']}: dropped_spans must be an integer")
    for key, pattern in (
        ("root_span_id", _SPAN_ID),
        ("parent_run_id", _RUN_ID),
        ("parent_span_id", _SPAN_ID),
    ):
        value = run[key]
        _check(
            value is None or (isinstance(value, str) and bool(pattern.fullmatch(value))),
            f"run {run['id']}: bad {key}",
        )
    _check(_is_str(run["parent_source"], nullable=True), f"run {run['id']}: bad parent_source")


def _check_event(run_id: str, event: Any) -> None:
    _check(isinstance(event, dict), f"run {run_id}: event must be an object")
    unknown = set(event) - set(EVENT_KEYS)
    _check(not unknown, f"run {run_id}: unknown event keys: {sorted(unknown)}")
    missing = set(EVENT_KEYS) - set(event)
    _check(not missing, f"run {run_id}: event is missing {sorted(missing)}")
    span = event["span_id"]
    _check(isinstance(span, str) and bool(_SPAN_ID.fullmatch(span)), f"run {run_id}: bad span id")
    where = f"run {run_id} span {span}"
    parent = event["parent_span_id"]
    _check(
        parent is None or (isinstance(parent, str) and bool(_SPAN_ID.fullmatch(parent))),
        f"{where}: bad parent_span_id",
    )
    for key in ("kind", "name", "status"):
        _check(_is_str(event[key]), f"{where}: {key} must be a string")
    _check(_is_str(event["status_message"], nullable=True), f"{where}: bad status_message")
    _check(_is_int(event["start_time_ns"]), f"{where}: start_time_ns must be an integer")
    _check(_is_int(event["end_time_ns"], nullable=True), f"{where}: bad end_time_ns")
    _check(isinstance(event["attributes"], dict), f"{where}: attributes must be an object")
    _check(isinstance(event["span_events"], list), f"{where}: span_events must be a list")


def read(
    raw: IO[bytes], *, max_bytes: int | None = None, max_line_bytes: int | None = None
) -> Iterator[Record]:
    """Read and validate a bundle (plain or gzip) line by line, yielding its records.

    Raises :class:`BundleError` as soon as something is wrong: an unknown line type or key,
    a newer ``schema_version``, events out of order or not matching their run line's count,
    a ``content_sha256`` or file ``sha256`` mismatch, or no end record (a truncated file).
    A run's records have all been yielded before its hash is checked, so a consumer must
    not commit a run until the next ``run`` or ``end`` record arrives. ``max_bytes`` caps
    the decompressed size and ``max_line_bytes`` each line, checked while reading
    (:class:`BundleTooLarge`).
    """
    stream = open_input(raw)
    sha = hashlib.sha256()
    lines = _lines(stream, max_bytes, max_line_bytes)
    runs = events = 0
    current: tuple[str, int, str, ContentHash] | None = None  # id, events left, hash, hasher
    last_order: tuple[int, str] | None = None
    seen_runs: set[str] = set()
    ended = False

    def finish_run() -> None:
        if current is None:
            return
        run_id, left, expected, hasher = current
        _check(left == 0, f"run {run_id}: {left} fewer events than its event_count")
        _check(
            hasher.hexdigest() == expected,
            f"run {run_id}: content_sha256 doesn't match its events (corrupt bundle)",
        )

    for number, line in enumerate(lines, 1):
        _check(not ended, "data after the end record")
        # Nesting is checked before parsing (json.loads recurses per level), and lone
        # surrogates after: they decode, but can't be encoded, stored or hashed.
        depth = jsonsafe.depth_over(line, MAX_LINE_DEPTH)
        if depth is not None:
            raise BundleError(
                f"line {number} is nested {depth} levels deep; the limit is {MAX_LINE_DEPTH}"
            )
        try:
            doc = json.loads(line)
        except ValueError as exc:
            raise BundleError(f"line {number} isn't valid JSON: {exc}") from exc
        if jsonsafe.may_hold_surrogate_escape(line) and jsonsafe.has_lone_surrogate(doc):
            raise BundleError(f"line {number}: {_SURROGATE}")
        _check(isinstance(doc, dict), f"line {number} isn't a JSON object")
        kind = doc.get("type")
        if number == 1:
            _check(kind == "header", "a bundle starts with a header line")
            _check_header(doc)
            sha.update(line)
            yield Record("header", doc)
            continue
        _check(kind in _LINE_KEYS, f"line {number}: unknown line type {kind!r}")
        keys = _LINE_KEYS[kind]
        _check(set(doc) == keys, f"line {number}: {kind} line keys must be {sorted(keys)}")
        if kind == "end":
            finish_run()
            current = None
            _check(doc["runs"] == runs and doc["events"] == events, "end record counts don't match")
            _check(
                doc["sha256"] == sha.hexdigest(),
                "bundle sha256 doesn't match its contents (corrupt bundle)",
            )
            ended = True
            yield Record("end", doc)
            continue
        sha.update(line)
        if kind == "run":
            finish_run()
            run = doc["run"]
            _check_run(run)
            count, expected = doc["event_count"], doc["content_sha256"]
            _check(_is_int(count) and count >= 0, f"run {run['id']}: bad event_count")
            _check(
                isinstance(expected, str) and bool(_SHA256.fullmatch(expected)),
                f"run {run['id']}: bad content_sha256",
            )
            _check(run["id"] not in seen_runs, f"run {run['id']} appears twice")
            seen_runs.add(run["id"])
            current = (run["id"], count, expected, ContentHash(run))
            last_order = None
            runs += 1
            yield Record("run", doc)
            continue
        # event
        _check(current is not None, f"line {number}: an event before any run line")
        assert current is not None
        run_id, left, expected, hasher = current
        _check(
            doc["run_id"] == run_id,
            f"line {number}: event of run {doc['run_id']} under run {run_id}",
        )
        _check(left > 0, f"run {run_id}: more events than its event_count")
        event = doc["event"]
        _check_event(run_id, event)
        order = event_order(event)
        _check(
            last_order is None or order > last_order,
            f"run {run_id}: events are not in (start_time_ns, span_id) order",
        )
        last_order = order
        hasher.add(event)
        current = (run_id, left - 1, expected, hasher)
        events += 1
        yield Record("event", doc)
    _check(ended, "bundle has no end record (truncated?)")


def gzipped(chunks: Iterable[bytes], level: int = 6) -> Iterator[bytes]:
    """Gzip a stream of byte chunks as it goes (deterministic: no file name or time)."""
    import zlib

    compressor = zlib.compressobj(level, zlib.DEFLATED, 31)  # 31: gzip container
    for chunk in chunks:
        out = compressor.compress(chunk)
        if out:
            yield out
    yield compressor.flush()
