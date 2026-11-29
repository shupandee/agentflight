"""Run export: the bundle format (agentflight.bundle), agentflight-server export, and
GET /v1/runs/{id}/export and GET /v1/export."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from agentflight import attributes as A
from agentflight import bundle, redaction
from agentflight.server import create_app, export, service
from agentflight.server.cli import main
from agentflight.server.db import make_engine, session_factory
from agentflight.server.models import Base, Event, Run
from agentflight.server.schemas import SpanIn
from agentflight.server.settings import Settings, parse_api_keys
from tests.conftest import TEST_KEY
from tests.test_diff_server import sid, spans
from tests.test_redaction import CANARY, POLICY

A_RUN = "a1" * 16
B_RUN = "b2" * 16
C_RUN = "c3" * 16
D_RUN = "d4" * 16
READ_KEY = "reader-key-0123456789abcdef0123456789"
INGEST_KEY = "ingest-key-0123456789abcdef0123456789"
TEST_URL = os.environ.get("AGENTFLIGHT_TEST_DATABASE_URL", "")


def run_spans(run_id: str, results: list[str], **root: Any) -> list[dict[str, Any]]:
    out = spans(run_id, results)
    out[0]["attributes"].update(root)
    return out


def store(engine: Engine, run_id: str, results: list[str], **root: Any) -> None:
    with session_factory(engine)() as session:
        service.ingest_spans(session, [SpanIn(**s) for s in run_spans(run_id, results, **root)])


def export_bytes(engine: Engine, run_ids: list[str], **kw: Any) -> bytes:
    with session_factory(engine)() as session:
        return b"".join(export.Export(session, run_ids, **kw))


def records(data: bytes) -> list[bundle.Record]:
    return list(bundle.read(io.BytesIO(data)))


def lines(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.splitlines()]


def make(engine: Engine, **settings: Any) -> TestClient:
    settings.setdefault("api_key", TEST_KEY)
    app = create_app(engine, Settings(**settings))
    return TestClient(app, headers={"Authorization": f"Bearer {TEST_KEY}"})


@pytest.fixture
def file_engine(tmp_path: Path) -> Iterator[Engine]:
    """A database the CLI can open by URL: the Postgres test database, or a SQLite file."""
    engine = make_engine(TEST_URL or f"sqlite:///{tmp_path / 'export.db'}")

    def reset() -> None:
        # CI's migration step (upgrade, then downgrade base) leaves an empty alembic_version.
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
        Base.metadata.drop_all(engine)

    reset()
    Base.metadata.create_all(engine)
    yield engine
    reset()
    engine.dispose()


@pytest.fixture
def cli_db(file_engine: Engine) -> Iterator[str]:
    with file_engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        conn.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": export.head_revision()})
    yield file_engine.url.render_as_string(hide_password=False)


# --- the format ----------------------------------------------------------------------------


def test_export_bundle_header_and_trailer(engine: Engine) -> None:
    store(engine, A_RUN, ["one", "two"])
    store(engine, B_RUN, ["three"])
    data = export_bytes(engine, [A_RUN, B_RUN], bundle_id="bundle-1")
    assert data.endswith(b"\n") and b"\r" not in data
    parsed = lines(data)
    header, end = parsed[0], parsed[-1]
    assert header["type"] == "header" and header["format"] == "agentflight-bundle"
    assert header["schema_version"] == 1 and header["bundle_id"] == "bundle-1"
    assert header["source"]["dialect"] == engine.dialect.name
    assert header["redaction"] == {"export_policy": None}
    assert set(header) == bundle.HEADER_KEYS
    assert [p["type"] for p in parsed] == [
        "header",
        "run",
        "event",
        "event",
        "event",
        "run",
        "event",
        "event",
        "end",
    ]
    assert end == {
        "type": "end",
        "runs": 2,
        "events": 5,
        "sha256": hashlib.sha256(data[: data.rindex(b'{"type":"end"')]).hexdigest(),
    }
    run_line = parsed[1]
    assert run_line["event_count"] == 3
    events = [p["event"] for p in parsed[2:5]]
    assert run_line["content_sha256"] == bundle.content_sha256(run_line["run"], events)
    assert events == sorted(events, key=bundle.event_order)
    # the reader accepts it, and gzip is detected by magic bytes
    assert [r.type for r in records(data)] == [p["type"] for p in parsed]
    assert [r.type for r in records(b"".join(bundle.gzipped([data])))] == [
        p["type"] for p in parsed
    ]


def test_export_is_stored_form_without_derived_columns(engine: Engine) -> None:
    root = {A.RUN_METADATA: json.dumps({"team": "core"})}
    store(engine, A_RUN, ['héllo 😀 "quoted"'], **root)
    with session_factory(engine)() as session:
        run = session.get(Run, A_RUN)
        assert run is not None and run.tool_calls == 1
        stored = {e.span_id: e for e in session.scalars(select(Event).where(Event.run_id == A_RUN))}
        parsed = lines(export_bytes(engine, [A_RUN]))
        run_out = parsed[1]["run"]
        assert set(run_out) == set(bundle.RUN_KEYS)
        for derived in (
            "event_count",
            "llm_calls",
            "tool_calls",
            "errors",
            "tokens_in",
            "cost_usd",
        ):
            assert derived not in run_out
        assert run_out["metadata"] == {"team": "core"} and run_out["status"] == "ok"
        for line in parsed[2:-1]:
            event = line["event"]
            assert set(event) == set(bundle.EVENT_KEYS)  # no model, tool_name, tokens...
            row = stored[event["span_id"]]
            assert event["attributes"] == row.attributes  # verbatim, payloads as JSON strings
            assert event["span_events"] == row.span_events
        tool = next(
            p["event"] for p in parsed if p["type"] == "event" and p["event"]["kind"] == "tool"
        )
        assert isinstance(tool["attributes"][A.TOOL_ARGS], str)  # stored form, not parsed


def test_export_streams_in_chunks(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    """Events are read with yield_per (a server-side cursor on Postgres) and spooled past
    SPOOL_MEMORY to a temporary file, so memory while exporting stays far below the run's
    size."""
    big = "x" * 4_000
    rows = [
        {
            "trace_id": A_RUN,
            "span_id": sid(i + 2),
            "parent_span_id": sid(1),
            "name": "tool:search",
            "start_time_ns": 2_000 + i,
            "end_time_ns": 2_500 + i,
            "status": "ok",
            "attributes": {A.KIND: A.TOOL, A.TOOL_NAME: "search", A.TOOL_RESULT: f"{i} {big}"},
        }
        for i in range(3_000)
    ]
    with session_factory(engine)() as session:
        service.ingest_spans(session, [SpanIn(**s) for s in spans(A_RUN, [])])
        for start in range(0, len(rows), 1_000):
            service.ingest_spans(session, [SpanIn(**s) for s in rows[start : start + 1_000]])
    seen: list[Any] = []
    real = Session.execute

    def spy(self: Session, statement: Any, *args: Any, **kwargs: Any) -> Any:
        seen.append(statement.get_execution_options().get("yield_per"))
        return real(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", spy)
    monkeypatch.setattr(export, "SPOOL_MEMORY", 256 * 1024)  # then a temporary file
    total = 0
    tracemalloc.start()
    try:
        with session_factory(engine)() as session:
            for chunk in export.Export(session, [A_RUN], chunk=100):
                total += len(chunk)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert seen.count(100) == 2  # the event query, once to hash and once to write
    assert total > 12_000_000
    assert peak < total / 4, (peak, total)


def _ids(data: bytes) -> list[str]:
    return [p["run"]["id"] for p in lines(data) if p["type"] == "run"]


def test_export_with_children_follows_parent_links_cycle_safe(engine: Engine) -> None:
    store(engine, A_RUN, ["parent"], **{A.RUN_PARENT_RUN_ID: D_RUN})  # D <-> A: a cycle
    store(engine, B_RUN, ["child"], **{A.RUN_PARENT_RUN_ID: A_RUN})
    store(engine, C_RUN, ["grandchild"], **{A.RUN_PARENT_RUN_ID: B_RUN})
    store(engine, D_RUN, ["loop"], **{A.RUN_PARENT_RUN_ID: A_RUN})
    with session_factory(engine)() as session:
        assert export.select_runs(session, [B_RUN]) == [B_RUN]  # nothing pulled in by default
        ids = export.select_runs(session, [B_RUN], with_children=True)
        assert ids == [B_RUN, C_RUN]  # down only, not up to the parent
        ids = export.select_runs(session, [A_RUN], with_children=True)
        assert ids[0] == A_RUN and sorted(ids) == sorted([A_RUN, B_RUN, C_RUN, D_RUN])
    data = export_bytes(engine, [B_RUN])
    run_b = lines(data)[1]["run"]
    assert run_b["parent_run_id"] == A_RUN  # a dangling link stays as an id
    assert _ids(data) == [B_RUN]


def test_export_with_replay_source(engine: Engine) -> None:
    store(engine, A_RUN, ["original"])
    store(engine, B_RUN, ["replayed"], **{A.REPLAY_SOURCE_RUN: A_RUN, A.REPLAY_MODE: "fork"})
    store(engine, C_RUN, ["replay of a replay"], **{A.REPLAY_SOURCE_RUN: B_RUN})
    store(engine, D_RUN, ["source not stored"], **{A.REPLAY_SOURCE_RUN: "e" * 32})
    with session_factory(engine)() as session:
        assert export.select_runs(session, [C_RUN]) == [C_RUN]
        assert export.select_runs(session, [C_RUN], with_replay_source=True) == [
            C_RUN,
            B_RUN,
            A_RUN,
        ]
        assert export.select_runs(session, [D_RUN], with_replay_source=True) == [D_RUN]
        assert export.select_runs(session, [A_RUN], with_replay_source=True) == [A_RUN]


def _redacting(engine: Engine, tmp_path: Path) -> TestClient:
    path = tmp_path / "policy.toml"
    path.write_text(POLICY)
    return make(engine, redaction_file=str(path))


def test_export_never_contains_redacted_originals(engine: Engine, tmp_path: Path) -> None:
    with _redacting(engine, tmp_path) as c:
        resp = c.post(
            "/v1/spans", json={"spans": run_spans(A_RUN, [f"key {CANARY} and secret-sauce"])}
        )
        assert resp.status_code == 202
        for url in (f"/v1/runs/{A_RUN}/export", "/v1/export", f"/v1/runs/{A_RUN}/export?gzip=true"):
            body = c.get(url).content
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            assert CANARY.encode() not in body and b"secret-sauce" not in body
            assert b"[REDACTED:openai]" in body and b"agentflight.redacted" in body
    assert CANARY.encode() not in export_bytes(engine, [A_RUN])


def test_export_not_retroactive_by_default(engine: Engine, tmp_path: Path) -> None:
    store(engine, A_RUN, [f"stored before the policy: {CANARY}"])  # no policy at ingest
    with _redacting(engine, tmp_path) as c:  # the server now has a policy
        body = c.get(f"/v1/runs/{A_RUN}/export").content
    assert CANARY.encode() in body  # exported as stored
    assert lines(body)[0]["redaction"] == {"export_policy": None}


def test_export_redaction_file_merges_maps_and_leaves_db_untouched(
    file_engine: Engine, cli_db: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Stored with a first policy that only knows "internal"; exported with the full one.
    first = tmp_path / "first.toml"
    first.write_text("version = 1\n[[rules]]\nname = \"internal\"\npatterns = ['secret-[a-z]+']\n")
    with make(file_engine, redaction_file=str(first)) as c:
        result = f"secret-sauce then {CANARY} then secret-menu"
        assert c.post("/v1/spans", json={"spans": run_spans(A_RUN, [result])}).status_code == 202
    with session_factory(file_engine)() as session:
        before = [
            (e.span_id, e.attributes, e.span_events, e.status_message)
            for e in session.scalars(select(Event).order_by(Event.span_id))
        ]
    tool_before = next(a for _, a, _, _ in before if a.get(A.KIND) == A.TOOL)
    assert json.loads(tool_before[redaction.REDACTED]) == {
        A.TOOL_RESULT: {"rules": ["internal"], "count": 2}
    }
    policy = tmp_path / "policy.toml"
    policy.write_text(POLICY)
    out = tmp_path / "out.afb.jsonl"
    rc = main(["export", A_RUN, "--url", cli_db, "--redaction-file", str(policy), "-o", str(out)])
    assert rc == 0
    data = out.read_bytes()
    assert CANARY.encode() not in data
    header = lines(data)[0]
    assert header["redaction"]["export_policy"] == {
        "rules": ["keys", "openai", "bearer", "aws", "internal", "ssn"],
        "sha256": hashlib.sha256(POLICY.encode()).hexdigest(),
    }
    assert "secret-" not in json.dumps(header)  # rule names and a hash, never patterns
    tool = next(
        p["event"] for p in lines(data) if p["type"] == "event" and p["event"]["kind"] == "tool"
    )
    assert json.loads(tool["attributes"][redaction.REDACTED]) == {
        A.TOOL_RESULT: {"rules": ["internal", "openai"], "count": 3}
    }
    records(data)  # hashes are of the redacted copy, so the bundle verifies
    with session_factory(file_engine)() as session:
        after = [
            (e.span_id, e.attributes, e.span_events, e.status_message)
            for e in session.scalars(select(Event).order_by(Event.span_id))
        ]
    assert after == before  # the database is untouched
    assert any(CANARY in json.dumps(a) for _, a, _, _ in after)
    # the API does the same with the server's own policy, on request only
    with make(file_engine, redaction_file=str(policy)) as c:
        body = c.get(f"/v1/runs/{A_RUN}/export?apply_policy=true").content
        assert CANARY.encode() not in body
        assert lines(body)[0]["redaction"]["export_policy"]["rules"][0] == "keys"
    with make(file_engine) as c:
        resp = c.get(f"/v1/runs/{A_RUN}/export?apply_policy=true")
        assert resp.status_code == 400 and "AGENTFLIGHT_REDACTION_FILE" in resp.json()["detail"]


def test_merge_reports_unions_rules_and_sums_counts() -> None:
    old = json.dumps({"a": {"rules": ["x"], "count": 2}, "b": {"rules": ["y"], "count": 1}})
    new = {
        "a": {"rules": ["z", "x"], "count": 1, "over_cap": True},
        "c": {"rules": ["y"], "count": 1, "dropped": True},
    }
    assert json.loads(redaction.merge_reports(old, new) or "") == {
        "a": {"rules": ["x", "z"], "count": 3, "over_cap": True},
        "b": {"rules": ["y"], "count": 1},
        "c": {"rules": ["y"], "count": 1, "dropped": True},
    }
    assert redaction.merge_reports(None, None) is None
    assert redaction.merge_reports("not json", None) is None


def test_reapplying_policy_to_markers_is_noop() -> None:
    policy = redaction.Policy.from_dict(__import__("tomllib").loads(POLICY))
    first = redaction.redact_span_parts(
        policy, {"note": f"{CANARY} secret-x", "api_key": "k"}, [], None, max_chars=None
    )
    again = redaction.redact_span_parts(policy, first.attributes, [], None, max_chars=None)
    assert {k: v for k, v in again.attributes.items() if k != redaction.REDACTED} == {
        k: v for k, v in first.attributes.items() if k != redaction.REDACTED
    }
    assert redaction.REDACTED not in again.attributes  # nothing new matched


# --- reading and validation ----------------------------------------------------------------


@pytest.fixture
def sample(engine: Engine) -> bytes:
    store(engine, A_RUN, ["one", "two"])
    return export_bytes(engine, [A_RUN])


def _rewrite(data: bytes, index: int, change: Any, *, fix_sha: bool = True) -> bytes:
    """Change line ``index`` (a function of the parsed line) and recompute the file hash."""
    parsed = lines(data)
    parsed[index] = change(parsed[index])
    body = b"".join(bundle._line(p) for p in parsed[:-1])
    end = parsed[-1]
    if fix_sha:
        end = {**end, "sha256": hashlib.sha256(body).hexdigest()}
    return body + bundle._line(end)


def test_read_rejects_truncated_bundle_without_end(sample: bytes) -> None:
    without_end = sample[: sample.rindex(b'{"type":"end"')]
    with pytest.raises(bundle.BundleError, match="no end record"):
        records(without_end)
    with pytest.raises(bundle.BundleError, match="no end record"):
        records(sample[:-30])  # cut mid-line
    gz = b"".join(bundle.gzipped([sample]))
    with pytest.raises(bundle.BundleError):
        records(gz[: len(gz) // 2])


def test_read_rejects_checksum_mismatch(sample: bytes) -> None:
    # an edited event without updating the hashes: the file hash catches it
    edited = sample.replace(b'"one"', b'"0ne"')
    with pytest.raises(bundle.BundleError, match="sha256 doesn't match"):
        records(edited)

    # with the file hash recomputed, the run's content_sha256 still catches it
    def edit(line: dict[str, Any]) -> dict[str, Any]:
        line["event"]["name"] = "tool:other"
        return line

    with pytest.raises(bundle.BundleError, match="content_sha256 doesn't match"):
        records(_rewrite(sample, 2, edit))
    # a dropped event line
    parsed = lines(sample)
    del parsed[3]
    body = b"".join(bundle._line(p) for p in parsed[:-1])
    end = {
        **parsed[-1],
        "events": parsed[-1]["events"] - 1,
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    with pytest.raises(bundle.BundleError, match="fewer events"):
        records(body + bundle._line(end))


def test_read_rejects_newer_schema_version(sample: bytes) -> None:
    newer = _rewrite(sample, 0, lambda h: {**h, "schema_version": 2})
    with pytest.raises(bundle.BundleError, match="upgrade agentflight"):
        records(newer)


@pytest.mark.parametrize(
    ("index", "change", "message"),
    [
        (0, lambda h: {**h, "extra": 1}, "unknown header keys"),
        (1, lambda r: {**r, "run": {**r["run"], "event_count": 3}}, "unknown run keys"),
        (1, lambda r: {**r, "run": {**r["run"], "llm_calls": 3}}, "unknown run keys"),
        (2, lambda e: {**e, "event": {**e["event"], "model": "m"}}, "unknown event keys"),
        (2, lambda e: {**e, "extra": True}, "event line keys"),
        (2, lambda e: {**e, "type": "span"}, "unknown line type"),
        (2, lambda e: {**e, "event": {**e["event"], "span_id": "nope"}}, "bad span id"),
        (1, lambda r: {**r, "run": {**r["run"], "id": "A" * 32}}, "bad run id"),
    ],
)
def test_read_rejects_unknown_keys(sample: bytes, index: int, change: Any, message: str) -> None:
    with pytest.raises(bundle.BundleError, match=message):
        records(_rewrite(sample, index, change))


def test_read_caps_decompressed_size_and_line_length(sample: bytes) -> None:
    # a small, high-ratio archive: the cap counts decompressed bytes while reading
    bomb = sample.splitlines(keepends=True)[0] + b" " * 50_000_000 + b"\n"
    archive = b"".join(bundle.gzipped([bomb]))
    assert len(archive) < 100_000
    with pytest.raises(bundle.BundleTooLarge, match="decompressed size cap of 1,000,000 bytes"):
        records_capped = bundle.read(io.BytesIO(archive), max_bytes=1_000_000)
        list(records_capped)
    with pytest.raises(bundle.BundleTooLarge, match="line cap of 1,000 bytes"):
        list(bundle.read(io.BytesIO(archive), max_line_bytes=1_000))
    assert len(list(bundle.read(io.BytesIO(sample), max_line_bytes=100_000))) == 6


# --- consistency -------------------------------------------------------------------------


TRICKY = {
    "unicode": "é€😀 漢字 \u2028",
    "nested": {"z": 1, "a": [True, None, {"k": "v"}], "m": {"y": 2, "b": 3}},
    "float": 0.1,
    "half": 1.5,
    "big": 2**53 + 1,
    "neg": -7,
    "empty": {},
    "quotes": 'a "b" \\ c\nd\te',
}


def _tricky_spans(run_id: str) -> list[SpanIn]:
    out = run_spans(run_id, [json.dumps(TRICKY, ensure_ascii=False)])
    out[1]["attributes"].update({f"x.{k}": v for k, v in TRICKY.items() if not isinstance(v, dict)})
    out[1]["events"] = [{"name": "retry", "time_ns": 2_100, "attributes": {"n": 1, "why": "é"}}]
    out[1]["status"] = "error"
    out[1]["status_message"] = "boom ✗"
    return [SpanIn(**s) for s in out]


def _content(engine: Engine, run_id: str) -> tuple[str, list[dict[str, Any]]]:
    parsed = lines(export_bytes(engine, [run_id]))
    return parsed[1]["content_sha256"], [p["event"] for p in parsed if p["type"] == "event"]


def test_export_content_hash_stable_across_sqlite_and_postgres(engine: Engine) -> None:
    """The same spans stored in SQLite and in the test database (Postgres in CI) export
    to the same events and content_sha256."""
    other = make_engine("sqlite://")
    Base.metadata.create_all(other)
    try:
        for target in (engine, other):
            with session_factory(target)() as session:
                service.ingest_spans(session, _tricky_spans(A_RUN))
        here, there = _content(engine, A_RUN), _content(other, A_RUN)
        assert here == there
        tool = next(e for e in here[1] if e["kind"] == "tool")
        assert tool["attributes"]["x.big"] == 2**53 + 1 and tool["attributes"]["x.float"] == 0.1
        # a re-export is identical too (key order in JSONB doesn't matter)
        assert _content(engine, A_RUN) == here
    finally:
        other.dispose()


def test_export_hash_ignores_last_seen_and_import_attributes(engine: Engine) -> None:
    store(engine, A_RUN, ["one"])
    digest, _ = _content(engine, A_RUN)
    with session_factory(engine)() as session:
        run = session.get(Run, A_RUN)
        assert run is not None
        run.last_seen_ns = (run.last_seen_ns or 0) + 10**12
        root = session.get(Event, (sid(1), A_RUN))
        assert root is not None
        root.attributes = {
            **root.attributes,
            "agentflight.import.bundle_id": "x",
            "agentflight.import.imported_at_ns": 1,
            "agentflight.import.original_run_id": "y" * 32,
        }
        session.commit()
    assert _content(engine, A_RUN)[0] == digest
    with session_factory(engine)() as session:  # only those three, not the whole prefix
        root = session.get(Event, (sid(1), A_RUN))
        assert root is not None
        root.attributes = {**root.attributes, "agentflight.import.other": "x"}
        session.commit()
    assert _content(engine, A_RUN)[0] != digest
    with session_factory(engine)() as session:
        root = session.get(Event, (sid(1), A_RUN))
        assert root is not None
        root.attributes = {**root.attributes, "other": "x"}
        session.commit()
    assert _content(engine, A_RUN)[0] != digest


def test_export_stops_before_the_end_record_if_a_run_changes(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    store(engine, A_RUN, ["one", "two"])
    real = export.event_rows
    calls = 0

    def changing(session: Session, run_id: str, chunk: int = 500) -> Iterator[dict[str, Any]]:
        nonlocal calls
        calls += 1
        for event in real(session, run_id, chunk):
            if calls == 2 and event["kind"] == "tool":
                event = {**event, "name": "tool:changed"}
            yield event

    monkeypatch.setattr(export, "event_rows", changing)
    out: list[bytes] = []
    with session_factory(engine)() as session, pytest.raises(export.ExportError, match="changed"):
        for chunk in export.Export(session, [A_RUN]):
            out.append(chunk)
    with pytest.raises(bundle.BundleError, match="no end record"):
        records(b"".join(out))


# --- HTTP API ------------------------------------------------------------------------------


def test_export_api_requires_read(engine: Engine) -> None:
    keys = parse_api_keys(f"{READ_KEY}:read,{INGEST_KEY}:ingest")
    with TestClient(create_app(engine, Settings(scoped_keys=keys))) as c:
        c.post(
            "/v1/spans",
            json={"spans": run_spans(A_RUN, ["a"])},
            headers={"Authorization": f"Bearer {INGEST_KEY}"},
        )
        for url in (f"/v1/runs/{A_RUN}/export", "/v1/export"):
            assert c.get(url).status_code == 401
            assert c.get(url, headers={"Authorization": f"Bearer {INGEST_KEY}"}).status_code == 403
            ok = c.get(url, headers={"Authorization": f"Bearer {READ_KEY}"})
            assert ok.status_code == 200
            assert ok.headers["content-type"] == "application/x-ndjson"
            assert "attachment" in ok.headers["content-disposition"]
            assert [r.type for r in records(ok.content)] == [
                "header",
                "run",
                "event",
                "event",
                "end",
            ]


@pytest.mark.parametrize("bad", ["nope", "A" * 32, "a" * 31, "a" * 33, "e" * 32, "%00" + "a" * 29])
def test_export_api_404_for_malformed_or_unknown_run(api_client: TestClient, bad: str) -> None:
    resp = api_client.get(f"/v1/runs/{bad}/export")
    assert resp.status_code == 404 and resp.json()["detail"] == "run not found"


@pytest.fixture
def api_client(engine: Engine) -> Iterator[TestClient]:
    with make(engine) as c:
        yield c


def test_export_api_filters_links_and_headers(api_client: TestClient) -> None:
    c = api_client
    for run_id, name, start in ((A_RUN, "alpha", 1), (B_RUN, "beta", 2), (C_RUN, "alpha2", 3)):
        body = run_spans(run_id, ["x"])
        body[0]["name"] = f"run:{name}"
        body[0]["attributes"][A.RUN_NAME] = name
        body[0]["start_time_ns"] = start * 1_000
        if run_id == C_RUN:
            body[0]["attributes"][A.RUN_PARENT_RUN_ID] = B_RUN
        assert c.post("/v1/spans", json={"spans": body}).status_code == 202
    listed = [r["id"] for r in c.get("/v1/runs?name=alpha").json()["runs"]]
    assert _ids(c.get("/v1/export?name=alpha").content) == listed == [C_RUN, A_RUN]
    # the same order as the run list (B and C start at the same time)
    everything = [r["id"] for r in c.get("/v1/runs").json()["runs"]]
    assert _ids(c.get("/v1/export").content) == everything == [B_RUN, C_RUN, A_RUN]
    assert _ids(c.get("/v1/export?name=beta&with_children=true").content) == [B_RUN, C_RUN]
    assert _ids(c.get("/v1/export?name=nothing").content) == []
    plain = c.get(f"/v1/runs/{A_RUN}/export")
    assert plain.headers["content-type"] == "application/x-ndjson"
    assert plain.headers["content-disposition"] == (
        f'attachment; filename="agentflight-{A_RUN}.afb.jsonl"'
    )
    assert plain.headers["cache-control"] == "no-store"
    gz = c.get(f"/v1/runs/{A_RUN}/export?gzip=true")
    assert gz.headers["content-type"] == "application/gzip"
    assert gz.headers["content-disposition"] == (
        f'attachment; filename="agentflight-{A_RUN}.afb.jsonl.gz"'
    )
    assert _ids(gzip.decompress(gz.content)) == [A_RUN]
    many = c.get("/v1/export?name=alpha")
    assert (
        many.headers["content-disposition"] == 'attachment; filename="agentflight-export.afb.jsonl"'
    )


def test_export_api_refuses_over_the_run_cap_before_streaming(engine: Engine) -> None:
    for run_id in (A_RUN, B_RUN):
        store(engine, run_id, ["x"])
    store(engine, C_RUN, ["child"], **{A.RUN_PARENT_RUN_ID: A_RUN})
    store(engine, D_RUN, ["grandchild"], **{A.RUN_PARENT_RUN_ID: C_RUN})
    with make(engine, max_export_runs=2) as c:
        resp = c.get("/v1/export")
        assert resp.status_code == 413  # a JSON error, not a cut-off bundle
        assert resp.headers["content-type"] == "application/json"
        detail = resp.json()["detail"]
        assert detail.startswith("4 runs match, more than the server export cap of 2 runs")
        assert "AGENTFLIGHT_MAX_EXPORT_RUNS" in detail and "agentflight-server export" in detail
        assert c.get("/v1/export?has_parent=false").status_code == 200  # A and B
        # linked runs count: A and B match, and C and D are added
        resp = c.get("/v1/export?has_parent=false&with_children=true")
        assert resp.status_code == 413
        assert resp.json()["detail"].startswith(
            "2 runs match and 2 linked runs were added (4 in all), more than the server"
        )
        # an explicit id isn't capped, but what it pulls in is
        assert c.get(f"/v1/runs/{A_RUN}/export?with_children=true").status_code == 200
    with make(engine, max_export_runs=1) as c:
        resp = c.get(f"/v1/runs/{A_RUN}/export?with_children=true")
        assert resp.status_code == 413
        assert resp.json()["detail"].startswith("the linked runs come to 2, more than")
        assert c.get(f"/v1/runs/{A_RUN}/export").status_code == 200


def test_max_export_runs_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().max_export_runs == 500
    monkeypatch.setenv("AGENTFLIGHT_MAX_EXPORT_RUNS", "7")
    assert Settings.from_env().max_export_runs == 7
    with pytest.raises(RuntimeError, match="AGENTFLIGHT_MAX_EXPORT_RUNS must be positive"):
        Settings(api_key=TEST_KEY, max_export_runs=0).validate()


# --- CLI ------------------------------------------------------------------------------------


def test_cli_export_writes_a_bundle(
    file_engine: Engine, cli_db: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store(file_engine, A_RUN, ["one"])
    store(file_engine, B_RUN, ["two"], **{A.RUN_PARENT_RUN_ID: A_RUN})
    out = tmp_path / "runs.afb.jsonl.gz"
    assert main(["export", "--url", cli_db, "-o", str(out)]) == 0
    assert out.read_bytes()[:2] == b"\x1f\x8b" and not Path(f"{out}.partial").exists()
    assert sorted(_ids(gzip.decompress(out.read_bytes()))) == sorted([A_RUN, B_RUN])
    assert "exported 2 runs, 4 events" in capsys.readouterr().err
    assert main(["export", A_RUN, "--url", cli_db, "-o", str(tmp_path / "a.jsonl")]) == 0
    assert _ids((tmp_path / "a.jsonl").read_bytes()) == [A_RUN]
    assert (
        main(["export", A_RUN, "--with-children", "--url", cli_db, "-o", str(tmp_path / "b.jsonl")])
        == 0
    )
    assert _ids((tmp_path / "b.jsonl").read_bytes()) == [A_RUN, B_RUN]
    assert main(["export", "--has-parent", "--url", cli_db, "-o", str(tmp_path / "c.jsonl")]) == 0
    assert _ids((tmp_path / "c.jsonl").read_bytes()) == [B_RUN]
    capsys.readouterr()
    assert main(["export", "e" * 32, "--url", cli_db, "-o", str(tmp_path / "d.jsonl")]) == 2
    assert f"run {'e' * 32} not found" in capsys.readouterr().err
    assert not (tmp_path / "d.jsonl").exists()
    e = str(tmp_path / "e.jsonl")
    assert main(["export", "--max-runs", "1", "--url", cli_db, "-o", e]) == 2
    assert capsys.readouterr().err == (
        "agentflight-server: 2 runs match, more than --max-runs (1); narrow the filters or "
        "pass --max-runs 2 (or more) to export them\n"
    )
    # linked runs count toward the cap; an explicit id's expansion too
    linked = ["export", "--no-parent", "--with-children", "--max-runs", "1"]
    assert main([*linked, "--url", cli_db, "-o", e]) == 2
    assert capsys.readouterr().err.startswith(
        "agentflight-server: 1 runs match and 1 linked runs were added (2 in all), more than "
        "--max-runs (1) (--with-children/--with-replay-source runs count too); narrow the "
        "filters or pass --max-runs 2"
    )
    assert (
        main(["export", A_RUN, "--with-children", "--max-runs", "1", "--url", cli_db, "-o", e]) == 0
    )
    store(file_engine, C_RUN, ["three"], **{A.RUN_PARENT_RUN_ID: B_RUN})
    assert (
        main(["export", A_RUN, "--with-children", "--max-runs", "1", "--url", cli_db, "-o", e]) == 2
    )
    assert "the linked runs come to 2, more than --max-runs (1)" in capsys.readouterr().err
    assert main(["export", A_RUN, B_RUN, C_RUN, "--max-runs", "1", "--url", cli_db, "-o", e]) == 0


def test_export_refuses_unmigrated_database(
    file_engine: Engine, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    url = file_engine.url.render_as_string(hide_password=False)
    store(file_engine, A_RUN, ["one"])
    assert main(["export", A_RUN, "--url", url, "-o", str(tmp_path / "x.jsonl")]) == 2
    err = capsys.readouterr().err
    assert "not migrated" in err and "agentflight-server migrate" in err
    with file_engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32))"))
        conn.execute(text("INSERT INTO alembic_version VALUES ('0004')"))
    assert main(["export", A_RUN, "--url", url, "-o", str(tmp_path / "x.jsonl")]) == 2
    assert "at revision 0004, not 0005" in capsys.readouterr().err
    assert not (tmp_path / "x.jsonl").exists()


def test_cli_time_arguments() -> None:
    from agentflight.server.cli import _time_ns

    assert _time_ns("1700000000000000000") == 1_700_000_000_000_000_000
    assert _time_ns("2026-11-29") == 1_795_910_400_000_000_000
    assert _time_ns("2026-11-29T05:30:00+05:30") == 1_795_910_400_000_000_000


# --- review follow-ups ---------------------------------------------------------------------


def test_reader_accepts_runs_whose_parent_and_replay_source_are_not_in_the_bundle(
    engine: Engine,
) -> None:
    store(
        engine,
        B_RUN,
        ["replayed child"],
        **{A.RUN_PARENT_RUN_ID: A_RUN, A.REPLAY_SOURCE_RUN: C_RUN, A.REPLAY_MODE: "replay"},
    )
    data = export_bytes(engine, [B_RUN])  # neither A (parent) nor C (source) is in it
    parsed = records(data)
    run = parsed[1].data["run"]
    assert run["parent_run_id"] == A_RUN
    root = next(r.data["event"] for r in parsed if r.type == "event")
    assert root["attributes"][A.REPLAY_SOURCE_RUN] == C_RUN
    assert [r.type for r in parsed][-1] == "end"


def test_content_sha256_is_over_the_written_values_after_redaction(engine: Engine) -> None:
    store(engine, A_RUN, [f"key {CANARY}"])
    policy = export.ExportPolicy(
        redaction.Policy.from_dict(__import__("tomllib").loads(POLICY)), "0" * 64
    )
    plain = lines(export_bytes(engine, [A_RUN]))
    redacted = lines(export_bytes(engine, [A_RUN], policy=policy))
    events = [p["event"] for p in redacted if p["type"] == "event"]
    assert CANARY not in json.dumps(events)
    # recomputed from the lines as written, it matches; the stored values give another hash
    assert redacted[1]["content_sha256"] == bundle.content_sha256(redacted[1]["run"], events)
    assert redacted[1]["content_sha256"] != plain[1]["content_sha256"]


def test_export_api_connection_ends_abnormally_on_abort(
    file_engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    """A span the export policy can't redact (reject mode) stops the stream: the client
    gets an incomplete chunked transfer, never an end record, and neither the response
    nor the server log holds the value."""
    import threading

    import httpx
    import uvicorn

    secret = "BOOM-value-that-must-not-leak-4242"
    store(file_engine, A_RUN, ["fine"])
    store(file_engine, B_RUN, [f"before {secret} after"])
    real = redaction.Policy.redact_value

    def failing(self: redaction.Policy, key: str, value: Any, *args: Any, **kw: Any) -> Any:
        if isinstance(value, str) and secret in value:
            raise RuntimeError(f"cannot redact {value}")  # an error that carries the value
        return real(self, key, value, *args, **kw)

    monkeypatch.setattr(redaction.Policy, "redact_value", failing)
    caplog.set_level("ERROR")
    path = tmp_path / "policy.toml"
    path.write_text(POLICY)
    app = create_app(
        file_engine,
        Settings(api_key=TEST_KEY, redaction_file=str(path), redaction_on_error="reject"),
    )
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            threading.Event().wait(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        received = b""
        with (
            pytest.raises(httpx.RemoteProtocolError, match="incomplete"),
            httpx.stream(
                "GET",
                f"http://127.0.0.1:{port}/v1/export?apply_policy=true",
                headers={"Authorization": f"Bearer {TEST_KEY}"},
                timeout=30,
            ) as resp,
        ):
            assert resp.status_code == 200
            assert "content-length" not in resp.headers  # chunked
            for chunk in resp.iter_bytes():
                received += chunk
    finally:
        server.should_exit = True
        thread.join(10)
    assert received.startswith(b'{"type":"header"') and A_RUN.encode() in received
    assert b'"type":"end"' not in received and B_RUN.encode() not in received
    assert secret.encode() not in received
    with pytest.raises(bundle.BundleError, match="no end record"):
        records(received)
    assert "redaction failed" in caplog.text and secret not in caplog.text


def test_export_reads_each_run_in_its_own_read_transaction(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One read transaction per run (not one for the whole export): REPEATABLE READ on
    Postgres, an explicit BEGIN on SQLite, both passes inside it."""
    from sqlalchemy import event as sa_event

    for run_id in (A_RUN, B_RUN, C_RUN):
        store(engine, run_id, ["x"])
    seen: list[tuple[str, int, str]] = []
    begins = 0

    def on_begin(conn: Any) -> None:
        nonlocal begins
        begins += 1

    real = export.event_rows

    def watching(session: Session, run_id: str, chunk: int = 500) -> Iterator[dict[str, Any]]:
        conn = session.connection()
        if engine.dialect.name == "postgresql":
            level = conn.exec_driver_sql("SHOW transaction_isolation").scalar()
        else:
            dbapi = conn.connection.dbapi_connection
            level = "in transaction" if dbapi.in_transaction else "autocommit"  # type: ignore[union-attr]
        seen.append((run_id, begins, str(level)))
        yield from real(session, run_id, chunk)

    sa_event.listen(engine, "begin", on_begin)
    monkeypatch.setattr(export, "event_rows", watching)
    try:
        records(export_bytes(engine, [A_RUN, B_RUN, C_RUN]))
    finally:
        sa_event.remove(engine, "begin", on_begin)
    expected = "repeatable read" if engine.dialect.name == "postgresql" else "in transaction"
    assert [level for _, _, level in seen] == [expected] * 6
    # both passes of a run share a transaction; each run starts a new one
    by_run = {run_id: {b for r, b, _ in seen if r == run_id} for run_id in (A_RUN, B_RUN, C_RUN)}
    assert all(len(b) == 1 for b in by_run.values())
    assert len({next(iter(b)) for b in by_run.values()}) == 3


def test_export_is_consistent_while_the_server_records(
    file_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write to the run between the two passes doesn't abort the export or leak into
    it: the run is exported as it was when its read began, and the write goes through
    (on SQLite it waits for the run's read transaction)."""
    import threading

    store(file_engine, A_RUN, ["one", "two"])
    url = file_engine.url.render_as_string(hide_password=False)
    writer_engine = make_engine(url)
    errors: list[BaseException] = []

    def write() -> None:
        try:
            with session_factory(writer_engine)() as session:
                changed = run_spans(A_RUN, ["changed", "two", "three"])
                service.ingest_spans(session, [SpanIn(**s) for s in changed])
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    writer = threading.Thread(target=write)
    real = export.event_rows
    calls = 0

    def racing(session: Session, run_id: str, chunk: int = 500) -> Iterator[dict[str, Any]]:
        nonlocal calls
        calls += 1
        for i, event in enumerate(real(session, run_id, chunk)):
            if calls == 1 and i == 1:
                writer.start()
                writer.join(0.5)  # Postgres: committed by now; SQLite: waiting on our read
            yield event

    monkeypatch.setattr(export, "event_rows", racing)
    try:
        data = export_bytes(file_engine, [A_RUN])
        writer.join(10)
    finally:
        writer_engine.dispose()
    assert not errors and not writer.is_alive()
    parsed = records(data)  # count and hashes agree
    results = [
        r.data["event"]["attributes"].get(A.TOOL_RESULT) for r in parsed if r.type == "event"
    ]
    assert results == [None, "one", "two"]
    assert parsed[1].data["event_count"] == 3
    with session_factory(file_engine)() as session:
        run = session.get(Run, A_RUN)
        assert run is not None and run.event_count == 4  # the write went through


# floats: integral floats hash as integers, so a run hashes the same on SQLite and on
# Postgres, where JSONB keeps numbers as exact decimals (1e20 comes back as an int).
def _floats() -> list[float]:
    import random

    rng = random.Random(20261129)
    values = [
        0.0,
        -0.0,
        1.0,
        -1.0,
        2.0,
        0.1,
        -0.1,
        1.5,
        1 / 3,
        2.0**53,
        2.0**53 + 2,
        2.0**63,
        2.0**64,
        1e15,
        1e16,
        1e20,
        -1e20,
        1.2345678901234567e25,
        1e100,
        1e300,
        1.7976931348623157e308,
        5e-324,
        2.2250738585072014e-308,
        1e-7,
        123456789.125,
        3.141592653589793,
    ]
    for _ in range(300):
        exponent = rng.randint(-300, 300)
        values.append(rng.uniform(-10, 10) * 10.0**exponent)
        values.append(float(rng.randint(-(10**18), 10**18)) * 10.0 ** rng.randint(0, 40))
    return values


def test_canonical_hash_normalizes_numbers() -> None:
    assert bundle.canonical({"a": [1e20, -0.0, 2.0, 0.5, True, None, 10**30]}) == (
        b'{"a":[100000000000000000000,0,2,0.5,true,null,1000000000000000000000000000000]}'
    )
    assert bundle.canonical(1e300) == b"1" + b"0" * 300  # the decimal 1e300, not the binary
    assert bundle.canonical({"x": 2.0}) == bundle.canonical({"x": 2})
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(bundle.BundleError, match="NaN and Infinity"):
            bundle.canonical({"x": [bad]})


def test_float_hash_parity_between_sqlite_and_postgres(engine: Engine) -> None:
    values = _floats()
    body = run_spans(A_RUN, ["x"])
    body[1]["attributes"].update(
        {"x.floats": values, "x.nested": {"deep": [{"v": v} for v in values[:50]]}}
    )
    body[1]["attributes"]["x.one"] = 1e20
    other = make_engine("sqlite://")
    Base.metadata.create_all(other)
    try:
        for target in (engine, other):
            with session_factory(target)() as session:
                service.ingest_spans(session, [SpanIn(**s) for s in body])
        here, there = _content(engine, A_RUN), _content(other, A_RUN)
        assert here[0] == there[0]  # the same content_sha256
        records(export_bytes(engine, [A_RUN]))  # and each bundle verifies
        tool_here = next(e for e in here[1] if e["kind"] == "tool")["attributes"]
        tool_there = next(e for e in there[1] if e["kind"] == "tool")["attributes"]
        assert tool_there["x.one"] == 1e20 and isinstance(tool_there["x.one"], float)
        if engine.dialect.name == "postgresql":
            # JSONB gives the large float back as an int: the case the normalization covers
            assert tool_here["x.one"] == 10**20 and isinstance(tool_here["x.one"], int)
    finally:
        other.dispose()


# --- spill files ---------------------------------------------------------------------------


@pytest.fixture
def spill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Spool past 1 KiB to a temporary file in ``tmp_path/tmp``; the files opened."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    monkeypatch.setattr(export, "SPOOL_MEMORY", 1024)
    opened: list[Any] = []
    real = export.spill_file

    def recording() -> Any:
        fh = real()
        opened.append(fh)
        return fh

    monkeypatch.setattr(export, "spill_file", recording)
    return opened


def test_export_spill_file_is_owner_only_unnamed_and_closed(
    engine: Engine, spill: list[Any]
) -> None:
    store(engine, A_RUN, ["x" * 5_000, "y" * 5_000])
    tmp = Path(tempfile.gettempdir())
    old = os.umask(0)  # even with a permissive umask
    try:
        with session_factory(engine)() as session:
            job = iter(export.Export(session, [A_RUN]))
            next(job)  # the header
            next(job)  # the run line: the run is spooled by now
            assert len(spill) == 1
            st = os.fstat(spill[0].fileno())
            assert stat.S_IMODE(st.st_mode) == 0o600
            assert st.st_nlink == 0  # no name: nobody can open it, and a crash removes it
            assert list(tmp.iterdir()) == []
            rest = b"".join(job)
    finally:
        os.umask(old)
    assert spill[0].closed
    assert b"y" * 5_000 in rest


def test_export_spill_file_is_removed_when_the_export_stops(
    engine: Engine, spill: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store(engine, A_RUN, ["x" * 5_000, "y" * 5_000])
    store(engine, B_RUN, ["z" * 5_000])
    # a client that goes away mid-run: the generator is closed
    with session_factory(engine)() as session:
        job = iter(export.Export(session, [A_RUN, B_RUN]))
        next(job), next(job), next(job)
        job.close()  # type: ignore[attr-defined]
    assert len(spill) == 1 and spill[0].closed
    # an export that stops on an error while the spool is being written
    real = export.event_rows
    calls = 0

    def failing(session: Session, run_id: str, chunk: int = 500) -> Iterator[dict[str, Any]]:
        nonlocal calls
        calls += 1
        for n, event in enumerate(real(session, run_id, chunk)):
            if calls == 2 and n == 2:
                raise export.ExportError("stopped")
            yield event

    monkeypatch.setattr(export, "event_rows", failing)
    with session_factory(engine)() as session, pytest.raises(export.ExportError):
        b"".join(export.Export(session, [A_RUN]))
    assert len(spill) == 2 and spill[1].closed
    assert list(Path(tempfile.gettempdir()).iterdir()) == []


def test_export_spool_is_bounded(
    engine: Engine, file_engine: Engine, cli_db: str, tmp_path: Path, spill: list[Any]
) -> None:
    store(engine, A_RUN, ["x" * 5_000, "y" * 5_000])
    with pytest.raises(export.ExportError, match="larger than the export spool cap"):
        export_bytes(engine, [A_RUN], max_spool_bytes=8_000)
    assert spill and all(f.closed for f in spill)
    assert export_bytes(engine, [A_RUN], max_spool_bytes=100_000).count(b"\n") == 6
    # the CLI flag and the server setting
    store(file_engine, A_RUN, ["x" * 5_000])
    out = tmp_path / "out.afb.jsonl"
    assert main(["export", A_RUN, "--url", cli_db, "-o", str(out), "--max-spool-bytes", "100"])
    assert not out.exists() and not Path(f"{out}.partial").exists()
    assert main(["export", A_RUN, "--url", cli_db, "-o", str(out)]) == 0
    assert Settings().max_export_spool_bytes == export.DEFAULT_MAX_SPOOL_BYTES == 2**30
    with pytest.raises(RuntimeError, match="AGENTFLIGHT_MAX_EXPORT_SPOOL_BYTES"):
        Settings(api_key=TEST_KEY, max_export_spool_bytes=0).validate()
    with make(engine, max_export_spool_bytes=8_000) as c, pytest.raises(export.ExportError):
        c.get(f"/v1/runs/{A_RUN}/export")  # the stream stops (the client sees it cut)


_CRASH_SCRIPT = """
import sys, time
from agentflight.server import export
from agentflight.server.db import make_engine, session_factory
export.SPOOL_MEMORY = 1024
real = export.Spool.chunks
def stalled(self, size=65536):
    print(self.file.fileno(), flush=True)
    time.sleep(600)
    yield from real(self, size)
export.Spool.chunks = stalled
with session_factory(make_engine(sys.argv[1]))() as session:
    for _ in export.Export(session, [sys.argv[2]]):
        pass
"""


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="needs /proc (Linux)")
def test_export_spill_file_does_not_outlive_a_crash(
    file_engine: Engine, cli_db: str, tmp_path: Path
) -> None:
    store(file_engine, A_RUN, ["x" * 5_000, "y" * 5_000])
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    env = {**os.environ, "TMPDIR": str(tmp)}
    proc = subprocess.Popen(
        [sys.executable, "-c", _CRASH_SCRIPT, cli_db, A_RUN],
        env=env,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        fd = proc.stdout.readline().strip()
        target = os.readlink(f"/proc/{proc.pid}/fd/{fd}")
        assert target.startswith(str(tmp)) and target.endswith("(deleted)")
        assert list(tmp.iterdir()) == []  # never had a name to leave behind
    finally:
        proc.kill()  # SIGKILL: no cleanup code runs
        proc.wait()
    assert list(tmp.iterdir()) == []
