"""Run export: the bundle format (agentflight.bundle), agentflight-server export, and
GET /v1/runs/{id}/export and GET /v1/export."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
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
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield engine
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS alembic_version"))
    Base.metadata.drop_all(engine)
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
    """Events are read with yield_per (a server-side cursor on Postgres), and memory while
    exporting stays far below the run's size."""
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
        root.attributes = {**root.attributes, "agentflight.import.bundle_id": "x"}
        session.commit()
    assert _content(engine, A_RUN)[0] == digest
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


def test_export_api_filters_limit_and_links(api_client: TestClient) -> None:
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
    # same order, limit and offset as the run list (B and C start at the same time)
    page = [r["id"] for r in c.get("/v1/runs?limit=1&offset=0").json()["runs"]]
    assert _ids(c.get("/v1/export?limit=1&offset=0").content) == page == [B_RUN]
    assert _ids(c.get("/v1/export?limit=1&with_children=true").content) == [B_RUN, C_RUN]
    assert c.get("/v1/export?limit=501").status_code == 422
    assert _ids(c.get("/v1/export?name=nothing").content) == []
    gz = c.get(f"/v1/runs/{A_RUN}/export?gzip=true")
    assert gz.headers["content-type"] == "application/gzip"
    assert gz.headers["content-disposition"].endswith('.afb.jsonl.gz"')
    assert _ids(gzip.decompress(gz.content)) == [A_RUN]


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
    assert (
        main(["export", "--max-runs", "1", "--url", cli_db, "-o", str(tmp_path / "e.jsonl")]) == 2
    )
    assert "more than 1 runs match" in capsys.readouterr().err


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
