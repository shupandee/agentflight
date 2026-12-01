"""Run import: agentflight-server import and POST /v1/import (agentflight.server.importer)."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError, OperationalError

import agentflight
from agentflight import attributes as A
from agentflight import bundle, redaction
from agentflight.replayer import Recording, RedactedInputError
from agentflight.server import create_app, export, importer, service
from agentflight.server.cli import main
from agentflight.server.db import make_engine, session_factory
from agentflight.server.models import Base, Event, Run
from agentflight.server.schemas import SpanIn
from agentflight.server.settings import Permission, Settings, parse_api_keys
from tests.conftest import TEST_KEY
from tests.test_diff_server import spans
from tests.test_export import TEST_URL, cli_db, export_bytes, file_engine, lines, make
from tests.test_redaction import CANARY, POLICY, _recorded_lookup, api, lookup, rec

__all__ = ["api", "cli_db", "file_engine", "rec"]  # fixtures used here

P_RUN = "a1" * 16  # a parent
C_RUN = "c3" * 16  # its sub-agent run
R_RUN = "e5" * 16  # a replay of the parent
X_RUN = "f6" * 16  # not in any bundle
IMPORT_KEY = "import-key-0123456789abcdef0123456789"
IMPORT_DELETE_KEY = "import-delete-key-0123456789abcdef0123456789"
INGEST_KEY = "ingest-key-0123456789abcdef0123456789"
READ_KEY = "reader-key-0123456789abcdef0123456789"
KEYS = parse_api_keys(
    f"{IMPORT_KEY}:import,{IMPORT_DELETE_KEY}:import+delete,{INGEST_KEY}:ingest,{READ_KEY}:read"
)
LIMITS = importer.ImportLimits(max_bytes=10**9, max_line_bytes=16 * 1024 * 1024, max_runs=1000)
PG = TEST_URL.startswith("postgresql")


def run_spans(run_id: str, results: list[str], **root: Any) -> list[dict[str, Any]]:
    """``spans()`` with span ids unique to the run (real span ids are random)."""
    out = spans(run_id, results)
    for s in out:
        s["span_id"] = run_id[:8] + s["span_id"][8:]
        if s.get("parent_span_id"):
            s["parent_span_id"] = run_id[:8] + s["parent_span_id"][8:]
    out[0]["attributes"].update(root)
    return out


def store(engine: Engine, run_id: str, results: list[str], **root: Any) -> None:
    with session_factory(engine)() as session:
        service.ingest_spans(session, [SpanIn(**s) for s in run_spans(run_id, results, **root)])


def new_engine(url: str = "sqlite://") -> Engine:
    engine = make_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    return engine


@pytest.fixture
def source() -> Iterator[Engine]:
    """A second database (in-memory SQLite) to export from."""
    engine = new_engine()
    yield engine
    engine.dispose()


def family(engine: Engine) -> bytes:
    """Parent, sub-agent run and replay of the parent, as one bundle."""
    store(engine, P_RUN, ["one", "two"], **{A.RUN_METADATA: json.dumps({"team": "a"})})
    store(engine, C_RUN, ["child"], **{A.RUN_PARENT_RUN_ID: P_RUN})
    store(engine, R_RUN, ["one"], **{A.REPLAY_SOURCE_RUN: P_RUN, A.REPLAY_MODE: "replay"})
    return export_bytes(engine, [P_RUN, C_RUN, R_RUN])


def do_import(
    engine: Engine, data: bytes, *, settings: Settings | None = None, **kw: Any
) -> importer.ImportReport:
    fh = tempfile.TemporaryFile()  # noqa: SIM115 (closed by the source)
    fh.write(data)
    src = importer.SpooledSource(fh)
    try:
        return importer.import_bundle(
            session_factory(engine),
            src,
            settings=settings or Settings(),
            limits=kw.pop("limits", LIMITS),
            **kw,
        )
    finally:
        src.close()


def statuses(report: importer.ImportReport) -> dict[str, str]:
    return {r.run_id: r.status for r in report.runs}


def run_ids(engine: Engine) -> set[str]:
    with session_factory(engine)() as session:
        return set(session.scalars(select(Run.id)))


def hash_of(engine: Engine, run_id: str) -> str | None:
    with session_factory(engine)() as session:
        return importer.stored_hash(session, run_id)


def root_attrs(engine: Engine, run_id: str) -> dict[str, Any]:
    with session_factory(engine)() as session:
        run = session.get(Run, run_id)
        assert run is not None and run.root_span_id
        event = session.get(Event, (run.root_span_id, run_id))
        assert event is not None
        return dict(event.attributes)


def run_hashes(data: bytes) -> dict[str, str]:
    return {d["run"]["id"]: d["content_sha256"] for d in lines(data) if d["type"] == "run"}


def rewrite(data: bytes, change: Any) -> bytes:
    """Apply ``change(doc)`` to every line and recompute both hashes (a valid bundle)."""
    docs = lines(data)
    for doc in docs:
        change(doc)
    out, sha = [], hashlib.sha256()
    i = 0
    while i < len(docs):
        doc = docs[i]
        if doc["type"] == "run":
            n = doc["event_count"]
            events = [d["event"] for d in docs[i + 1 : i + 1 + n]]
            doc["content_sha256"] = bundle.content_sha256(doc["run"], events)
        if doc["type"] == "end":
            doc["sha256"] = sha.hexdigest()
            out.append(json.dumps(doc).encode() + b"\n")
        else:
            line = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
            sha.update(line)
            out.append(line)
        i += 1
    return b"".join(out)


def importer_app(engine: Engine, **settings: Any) -> TestClient:
    settings.setdefault("api_key", TEST_KEY)
    settings.setdefault("scoped_keys", KEYS)
    return TestClient(create_app(engine, Settings(**settings)))


def post(c: TestClient, data: bytes, key: str = TEST_KEY, **params: Any) -> Any:
    return c.post(
        "/v1/import",
        content=data,
        params=params,
        headers={"Authorization": f"Bearer {key}", "Content-Type": bundle.MEDIA_TYPE},
    )


# --- the named tests (design §4) -------------------------------------------------------------


def test_import_recomputes_columns_and_totals(engine: Engine, source: Engine) -> None:
    llm = {
        "trace_id": P_RUN,
        "span_id": P_RUN[:8] + "000000aa",
        "parent_span_id": P_RUN[:8] + "00000001",
        "name": "llm:gpt",
        "start_time_ns": 1_500,
        "end_time_ns": 1_800,
        "status": "error",
        "attributes": {
            A.KIND: A.LLM,
            A.LLM_MODEL: "gpt-x",
            A.LLM_TOKENS_IN: 11,
            A.LLM_TOKENS_OUT: 7,
            A.LLM_COST_USD: 0.25,
        },
    }
    store(source, P_RUN, ["one"])
    with session_factory(source)() as session:
        service.ingest_spans(session, [SpanIn(**llm)])
    data = export_bytes(source, [P_RUN])
    assert b'"tokens_in"' not in data  # derived columns aren't in the bundle
    assert statuses(do_import(engine, data)) == {P_RUN: importer.IMPORTED}
    with session_factory(source)() as s1, session_factory(engine)() as s2:
        a, b = service.get_run(s1, P_RUN), service.get_run(s2, P_RUN)
        assert a is not None and b is not None
        keys = ("event_count", "llm_calls", "tool_calls", "errors", "error_events")
        for key in (*keys, "tokens_in", "tokens_out", "cost_usd", "status", "name"):
            assert getattr(a, key) == getattr(b, key), key
        assert (b.llm_calls, b.tokens_in, b.cost_usd, b.errors) == (1, 11, 0.25, 1)
        event = s2.get(Event, (llm["span_id"], P_RUN))
        assert event is not None and (event.model, event.tokens_out) == ("gpt-x", 7)


def test_import_preserves_otlp_root_status(engine: Engine, source: Engine) -> None:
    otlp_root = {
        "trace_id": P_RUN,
        "span_id": P_RUN[:16],
        "name": "handle-request",
        "start_time_ns": 1_000,
        "end_time_ns": 2_000,
        "status": "unset",  # OpenTelemetry's normal success
        "attributes": {"http.route": "/x"},
    }
    sdk_root = {**otlp_root, "trace_id": C_RUN, "span_id": C_RUN[:16]}
    sdk_root["attributes"] = {A.KIND: A.RUN, A.RUN_NAME: "unset-sdk"}
    with session_factory(source)() as session:
        service.ingest_spans(session, [SpanIn(**otlp_root)], roots={(P_RUN, P_RUN[:16])})
        service.ingest_spans(session, [SpanIn(**sdk_root)])
    data = export_bytes(source, [P_RUN, C_RUN])
    assert statuses(do_import(engine, data)) == {
        P_RUN: importer.IMPORTED,
        C_RUN: importer.IMPORTED,
    }
    with session_factory(engine)() as session:
        assert session.get(Run, P_RUN).status == "ok"  # type: ignore[union-attr]
        assert session.get(Run, C_RUN).status == "unknown"  # type: ignore[union-attr]


def test_import_same_bundle_twice_is_unchanged(engine: Engine, source: Engine) -> None:
    data = family(source)
    first = do_import(engine, data)
    assert set(statuses(first).values()) == {importer.IMPORTED} and first.ok
    second = do_import(engine, data)
    assert set(statuses(second).values()) == {importer.UNCHANGED} and second.ok
    for run_id in (P_RUN, C_RUN, R_RUN):
        assert hash_of(engine, run_id) == hash_of(source, run_id)


def test_import_conflict_on_differing_content_by_default(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])
    store(engine, P_RUN, ["one", "something else"])
    before = hash_of(engine, P_RUN)
    report = do_import(engine, data)
    (outcome,) = report.runs
    assert outcome.status == importer.CONFLICT and not report.ok
    assert outcome.reason is not None and before is not None
    assert before in outcome.reason and str(outcome.content_sha256) in outcome.reason
    assert "status ok" in outcome.reason and "3 events" in outcome.reason
    assert hash_of(engine, P_RUN) == before  # not written


def test_import_remap_is_deterministic_and_rewrites_parent_and_replay_source(
    engine: Engine, source: Engine
) -> None:
    data = family(source)
    bundle_id = lines(data)[0]["bundle_id"]
    hashes = run_hashes(data)
    new = {r: importer.remapped_id(r, hashes[r]) for r in (P_RUN, C_RUN, R_RUN)}
    assert (
        new[P_RUN]
        == hashlib.sha256(f"agentflight-import:{P_RUN}:{hashes[P_RUN]}".encode()).hexdigest()[:32]
    )
    report = do_import(engine, data, on_conflict="remap")
    assert set(statuses(report).values()) == {importer.REMAPPED}
    assert {r.run_id: r.stored_id for r in report.runs} == new
    assert run_ids(engine) == set(new.values())
    with session_factory(engine)() as session:
        child = session.get(Run, new[C_RUN])
        assert child is not None and child.parent_run_id == new[P_RUN]
    assert root_attrs(engine, new[C_RUN])[A.RUN_PARENT_RUN_ID] == new[P_RUN]
    assert root_attrs(engine, new[R_RUN])[A.REPLAY_SOURCE_RUN] == new[P_RUN]
    parent = root_attrs(engine, new[P_RUN])
    assert parent[A.IMPORT_ORIGINAL_RUN_ID] == P_RUN
    assert parent[A.IMPORT_BUNDLE_ID] == bundle_id
    again = do_import(engine, data, on_conflict="remap")
    assert set(statuses(again).values()) == {importer.UNCHANGED}
    assert {r.stored_id for r in again.runs} == set(new.values())


def test_import_remap_clears_external_references_and_keeps_them_as_provenance(
    engine: Engine, source: Engine
) -> None:
    """With remap every run gets a new id, so an id outside the bundle may name an
    unrelated run here (X_RUN below): the link is cleared, the bundle's value kept."""
    store(engine, X_RUN, ["unrelated local run"])
    store(source, C_RUN, ["child"], **{A.RUN_PARENT_RUN_ID: X_RUN})
    store(source, R_RUN, ["one"], **{A.REPLAY_SOURCE_RUN: X_RUN, A.REPLAY_MODE: "replay"})
    data = export_bytes(source, [C_RUN, R_RUN])
    assert do_import(engine, data, on_conflict="remap").ok
    hashes = run_hashes(data)
    new_c = importer.remapped_id(C_RUN, hashes[C_RUN])
    new_r = importer.remapped_id(R_RUN, hashes[R_RUN])
    with session_factory(engine)() as session:
        child = session.get(Run, new_c)
        assert child is not None
        assert (child.parent_run_id, child.parent_span_id, child.parent_source) == (
            None,
            None,
            None,
        )
    child_attrs = root_attrs(engine, new_c)
    assert A.RUN_PARENT_RUN_ID not in child_attrs
    assert child_attrs[A.IMPORT_ORIGINAL_PARENT_RUN_ID] == X_RUN
    assert child_attrs[A.IMPORT_ORIGINAL_RUN_ID] == C_RUN
    replay_attrs = root_attrs(engine, new_r)
    assert A.REPLAY_SOURCE_RUN not in replay_attrs
    assert replay_attrs[A.IMPORT_ORIGINAL_REPLAY_SOURCE_RUN] == X_RUN
    assert replay_attrs[A.REPLAY_MODE] == "replay"  # the rest of the replay record stays
    for key in (A.IMPORT_ORIGINAL_PARENT_RUN_ID, A.IMPORT_ORIGINAL_REPLAY_SOURCE_RUN):
        assert redaction.is_protected(key) and key in bundle.HASH_IGNORED_ATTRIBUTES
    # deterministic: the same bundle again is unchanged, not a second copy
    again = do_import(engine, data, on_conflict="remap")
    assert set(statuses(again).values()) == {importer.UNCHANGED}
    assert run_ids(engine) == {X_RUN, new_c, new_r}
    # exported again: the provenance travels; another import replaces it with its own
    copy = export_bytes(engine, [new_c])
    assert A.IMPORT_ORIGINAL_PARENT_RUN_ID.encode() in copy
    third = new_engine()
    assert do_import(third, copy).ok
    assert A.IMPORT_ORIGINAL_PARENT_RUN_ID not in root_attrs(third, new_c)


def test_import_remap_keeps_links_inside_the_bundle_and_without_remap_external_ones(
    engine: Engine, source: Engine
) -> None:
    data = family(source)  # the child and the replay point at the parent, in the bundle
    assert do_import(engine, data, on_conflict="remap").ok
    hashes = run_hashes(data)
    new_p = importer.remapped_id(P_RUN, hashes[P_RUN])
    child = root_attrs(engine, importer.remapped_id(C_RUN, hashes[C_RUN]))
    assert child[A.RUN_PARENT_RUN_ID] == new_p
    assert A.IMPORT_ORIGINAL_PARENT_RUN_ID not in child
    # skip-identical keeps the bundle's ids, so an external link is kept as it is
    other = new_engine()
    assert do_import(other, export_bytes(source, [C_RUN])).ok
    assert root_attrs(other, C_RUN)[A.RUN_PARENT_RUN_ID] == P_RUN
    assert A.IMPORT_ORIGINAL_PARENT_RUN_ID not in root_attrs(other, C_RUN)


def test_import_replace_needs_delete_permission(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])
    store(engine, P_RUN, ["old"])
    with importer_app(engine) as c:
        refused = post(c, data, IMPORT_KEY, on_conflict="replace")
        assert refused.status_code == 403 and "delete" in refused.json()["detail"]
        assert hash_of(engine, P_RUN) != hash_of(source, P_RUN)
        assert post(c, data, IMPORT_KEY).status_code == 409  # default: a conflict
        done = post(c, data, IMPORT_DELETE_KEY, on_conflict="replace")
        assert done.status_code == 200, done.text
        assert done.json()["runs"][0]["status"] == importer.REPLACED
    assert hash_of(engine, P_RUN) == hash_of(source, P_RUN)
    with session_factory(engine)() as session:
        assert session.get(Run, P_RUN).event_count == 3  # type: ignore[union-attr]


def test_import_requires_import_permission_not_ingest(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    assert Permission.IMPORT in parse_api_keys(f"{IMPORT_KEY}:import")[0][1]
    with importer_app(engine) as c:
        for key in (INGEST_KEY, READ_KEY):
            resp = post(c, data, key)
            assert resp.status_code == 403 and "import" in resp.json()["detail"]
        assert post(c, data, "not-a-key-0123456789abcdef0123456789").status_code == 401
        assert run_ids(engine) == set()
        assert post(c, data, IMPORT_KEY).status_code == 200
        assert post(c, data, TEST_KEY).json()["runs"][0]["status"] == importer.UNCHANGED


def _policy_app(engine: Engine, tmp_path: Path, policy: str = POLICY, **kw: Any) -> TestClient:
    path = tmp_path / "policy.toml"
    path.write_text(policy)
    return importer_app(engine, redaction_file=str(path), **kw)


def test_import_same_bundle_twice_with_target_policy_is_unchanged(
    engine: Engine, source: Engine, tmp_path: Path
) -> None:
    store(source, P_RUN, [f"key {CANARY}", "clean"])
    data = export_bytes(source, [P_RUN])
    assert CANARY.encode() in data  # the source had no policy
    with _policy_app(engine, tmp_path) as c:
        first = post(c, data)
        assert first.status_code == 200
        assert first.json()["runs"][0]["status"] == importer.IMPORTED
        second = post(c, data)
        assert second.status_code == 200, second.text
        assert second.json()["runs"][0]["status"] == importer.UNCHANGED  # not a conflict
        stored = c.get(f"/v1/runs/{P_RUN}/export").content
    assert CANARY.encode() not in stored
    assert first.json()["runs"][0]["content_sha256"] == hash_of(engine, P_RUN)
    assert hash_of(engine, P_RUN) != lines(data)[1]["content_sha256"]  # redacted copy


def test_import_remap_is_keyed_on_run_id_and_content_not_the_bundle(
    engine: Engine, source: Engine
) -> None:
    """The same run exported in two bundles and imported twice with remap is one copy;
    once it has changed (it kept recording), it is a second copy, as documented."""
    store(source, P_RUN, ["one", "two"])
    first = export_bytes(source, [P_RUN])
    second = export_bytes(source, [P_RUN])
    assert lines(first)[0]["bundle_id"] != lines(second)[0]["bundle_id"]
    a = do_import(engine, first, on_conflict="remap")
    b = do_import(engine, second, on_conflict="remap")
    assert statuses(a) == {P_RUN: importer.REMAPPED}
    assert statuses(b) == {P_RUN: importer.UNCHANGED}
    assert a.runs[0].stored_id == b.runs[0].stored_id
    assert run_ids(engine) == {a.runs[0].stored_id}
    extra = run_spans(P_RUN, ["three"])[1]
    extra["span_id"] = P_RUN[:8] + "0000abcd"
    with session_factory(source)() as session:  # the run grew on the source
        service.ingest_spans(session, [SpanIn(**extra)])
    c = do_import(engine, export_bytes(source, [P_RUN]), on_conflict="remap")
    assert statuses(c) == {P_RUN: importer.REMAPPED}
    assert c.runs[0].stored_id not in (None, a.runs[0].stored_id)
    assert len(run_ids(engine)) == 2


def test_import_remapped_id_existing_with_different_content_is_conflict(
    engine: Engine, source: Engine
) -> None:
    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])
    report = do_import(engine, data, on_conflict="remap")
    new = report.runs[0].stored_id
    assert new is not None
    extra = run_spans(new, ["three"])[1]
    extra["span_id"] = new[:8] + "0000abcd"
    with session_factory(engine)() as session:
        service.ingest_spans(session, [SpanIn(**extra)])
    before = hash_of(engine, new)
    again = do_import(engine, data, on_conflict="remap")
    assert statuses(again) == {P_RUN: importer.CONFLICT}
    assert hash_of(engine, new) == before


def test_import_applies_target_policy_and_keeps_source_redaction_map(
    engine: Engine, source: Engine, tmp_path: Path
) -> None:
    internal = "version = 1\n[[rules]]\nname = \"internal\"\npatterns = ['secret-[a-z]+']\n"
    path = tmp_path / "internal.toml"
    path.write_text(internal)
    with make(source, redaction_file=str(path)) as c:
        resp = c.post("/v1/spans", json={"spans": run_spans(P_RUN, [f"secret-sauce {CANARY}"])})
        assert resp.status_code == 202
    data = export_bytes(source, [P_RUN])
    assert b"secret-sauce" not in data and CANARY.encode() in data
    with _policy_app(engine, tmp_path) as c:
        assert post(c, data).status_code == 200
    with session_factory(engine)() as session:
        tool = session.scalars(
            select(Event).where(Event.run_id == P_RUN, Event.kind == A.TOOL)
        ).one()
        assert CANARY not in json.dumps(tool.attributes)
        report = json.loads(tool.attributes[redaction.REDACTED])
        assert report[A.TOOL_RESULT]["rules"] == ["internal", "openai"]
        assert report[A.TOOL_RESULT]["count"] == 2


def test_import_reject_mode_skips_whole_run(
    engine: Engine, source: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store(source, P_RUN, ["fine", "BOOM-value-0123"])
    store(source, C_RUN, ["fine too"])
    data = export_bytes(source, [P_RUN, C_RUN])
    real = redaction.Policy.redact_value

    def failing(self: redaction.Policy, key: str, value: Any, *a: Any, **k: Any) -> Any:
        if isinstance(value, str) and "BOOM" in value:
            raise RuntimeError("cannot redact")
        return real(self, key, value, *a, **k)

    monkeypatch.setattr(redaction.Policy, "redact_value", failing)
    with _policy_app(engine, tmp_path, redaction_on_error="reject") as c:
        resp = post(c, data)
    assert resp.status_code == 409
    body = resp.json()
    by_id = {r["run_id"]: r for r in body["runs"]}
    assert by_id[C_RUN]["status"] == importer.IMPORTED
    assert by_id[P_RUN]["status"] == importer.REFUSED
    assert P_RUN[:8] + "00000003" in by_id[P_RUN]["reason"]
    assert "BOOM" not in resp.text
    assert run_ids(engine) == {C_RUN}


def test_import_enforces_target_limits(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["x" * 5_000])
    store(source, C_RUN, ["short"])
    data = export_bytes(source, [P_RUN, C_RUN])
    report = do_import(engine, data, settings=Settings(max_attribute_chars=1_000))
    by_id = {r.run_id: r for r in report.runs}
    assert by_id[P_RUN].status == importer.REFUSED
    assert by_id[P_RUN].reason is not None
    assert A.TOOL_RESULT in by_id[P_RUN].reason and "limit of this server" in by_id[P_RUN].reason
    assert by_id[C_RUN].status == importer.IMPORTED
    assert run_ids(engine) == {C_RUN}


def test_import_rejects_truncated_bundle_without_end(
    engine: Engine, source: Engine, file_engine: Engine, cli_db: str, tmp_path: Path
) -> None:
    data = family(source)
    cut = data[: data.rindex(b'{"type":"end"')]  # every run complete, no end record
    for broken in (cut, data[: len(data) // 2], gzip.compress(data)[:-30]):
        with pytest.raises(importer.ImportRefused, match=r"end record|truncated|can't read"):
            do_import(engine, broken)
        with importer_app(engine) as c:
            resp = post(c, broken)
            assert resp.status_code == 400 and "nothing written" in resp.json()["detail"]
        path = tmp_path / "cut.afb.jsonl"
        path.write_bytes(broken)
        assert main(["import", str(path), "--url", cli_db]) == 2
    assert run_ids(engine) == set() and run_ids(file_engine) == set()


def test_import_rejects_checksum_mismatch(engine: Engine, source: Engine) -> None:
    data = family(source)
    tampered = data.replace(b'"child"', b'"chilD"')
    with pytest.raises(importer.ImportRefused, match="content_sha256 doesn't match"):
        do_import(engine, tampered)
    docs = lines(data)
    docs[-1]["sha256"] = "0" * 64
    bad_file = b"".join(json.dumps(d).encode() + b"\n" for d in docs)
    with pytest.raises(importer.ImportRefused, match="sha256"):
        do_import(engine, bad_file)
    assert run_ids(engine) == set()


def test_import_rejects_newer_schema_version(engine: Engine, source: Engine) -> None:
    data = rewrite(
        family(source), lambda d: d.update(schema_version=2) if d["type"] == "header" else None
    )
    with importer_app(engine) as c:
        resp = post(c, data)
    assert resp.status_code == 400 and "upgrade agentflight" in resp.json()["detail"]
    assert run_ids(engine) == set()


def test_import_rejects_unknown_keys(engine: Engine, source: Engine) -> None:
    def extra(doc: dict[str, Any]) -> None:
        if doc["type"] == "run":
            doc["run"]["event_count"] = 99  # a total, smuggled into the run object

    with pytest.raises(importer.ImportRefused, match="unknown run keys"):
        do_import(engine, rewrite(family(source), extra))
    assert run_ids(engine) == set()


def test_import_rejects_nul_on_postgres_with_message(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["before\x00after"])
    store(source, C_RUN, ["clean"])
    data = export_bytes(source, [P_RUN, C_RUN])
    report = do_import(engine, data)
    by_id = {r.run_id: r for r in report.runs}
    assert by_id[C_RUN].status == importer.IMPORTED
    if PG:
        assert by_id[P_RUN].status == importer.REFUSED
        assert by_id[P_RUN].reason == (
            f"span {P_RUN[:8]}00000002: attribute '{A.TOOL_RESULT}' contains a NUL "
            "character (\\u0000), which Postgres can't store"
        )
        assert run_ids(engine) == {C_RUN}
    else:  # SQLite stores it
        assert by_id[P_RUN].status == importer.IMPORTED


def test_import_refuses_unmigrated_database(
    source: Engine, file_engine: Engine, tmp_path: Path
) -> None:
    store(source, P_RUN, ["one"])
    path = tmp_path / "b.afb.jsonl"
    path.write_bytes(export_bytes(source, [P_RUN]))
    url = file_engine.url.render_as_string(hide_password=False)
    assert main(["import", str(path), "--url", url]) == 2
    assert run_ids(file_engine) == set()


def test_import_dry_run_writes_nothing(
    engine: Engine,
    source: Engine,
    file_engine: Engine,
    cli_db: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data = family(source)
    report = do_import(engine, data, dry_run=True)
    assert report.dry_run and set(statuses(report).values()) == {importer.IMPORTED}
    assert all(r.reason == "dry run: nothing written" for r in report.runs)
    assert run_ids(engine) == set()
    with importer_app(engine) as c:
        resp = post(c, data, dry_run="true")
        assert resp.status_code == 200 and resp.json()["dry_run"] is True
    assert run_ids(engine) == set()
    path = tmp_path / "b.afb.jsonl"
    path.write_bytes(data)
    assert main(["import", str(path), "--url", cli_db, "--dry-run"]) == 0
    out = capsys.readouterr()
    assert out.out.count("imported") == 3 and "dry run of bundle" in out.err
    assert run_ids(file_engine) == set()
    # a dry run reports conflicts too
    store(engine, P_RUN, ["different"])
    assert statuses(do_import(engine, data, dry_run=True))[P_RUN] == importer.CONFLICT


def test_import_api_body_limit(engine: Engine, source: Engine) -> None:
    data = family(source)
    with importer_app(engine, max_body_bytes=len(data) - 1) as c:
        resp = post(c, data)
    assert resp.status_code == 413
    assert run_ids(engine) == set()


def _bomb() -> bytes:
    header = json.dumps(
        {
            "type": "header",
            "format": bundle.FORMAT,
            "schema_version": 1,
            "bundle_id": "bomb",
            "exported_at_ns": 0,
            "agentflight_version": "0",
            "source": {"dialect": "sqlite", "db_revision": None},
            "redaction": {"export_policy": None},
        }
    ).encode()
    raw = header + b"\n" + b" " * 50_000_000 + b"\n"
    data = gzip.compress(raw, compresslevel=9)
    assert len(data) < 100_000  # a small high-ratio archive
    return data


def test_import_gzip_bomb_hits_decompressed_cap_api(engine: Engine) -> None:
    with importer_app(engine, max_import_bytes=1_000_000, max_body_bytes=64 * 2**20) as c:
        resp = post(c, _bomb())
    assert resp.status_code == 413
    assert "decompressed size cap of 1,000,000 bytes" in resp.json()["detail"]


def test_import_gzip_bomb_hits_decompressed_cap_cli(
    cli_db: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "bomb.afb.jsonl.gz"
    path.write_bytes(_bomb())
    assert main(["import", str(path), "--url", cli_db, "--max-bytes", "1000000"]) == 2
    assert "decompressed size cap of 1,000,000 bytes" in capsys.readouterr().err


def test_import_line_cap_enforced_while_streaming(engine: Engine, source: Engine) -> None:
    store(source, P_RUN, ["x" * 300_000])
    data = gzip.compress(export_bytes(source, [P_RUN]))
    assert len(data) < 100_000
    with importer_app(engine, max_body_bytes=200_000) as c:  # the body fits, a line doesn't
        resp = post(c, data)
    assert resp.status_code == 413 and "line cap of 200,000 bytes" in resp.json()["detail"]
    with pytest.raises(importer.ImportRefused, match="run cap"):
        do_import(engine, family(source), limits=importer.ImportLimits(10**9, 10**8, 2))
    assert run_ids(engine) == set()


def test_imported_run_replays_like_original(rec: TestClient, tmp_path: Path) -> None:
    recording = _recorded_lookup(rec)  # recorded into a server with a policy
    data = rec.get(f"/v1/runs/{recording.run_id}/export").content
    target = new_engine()
    assert statuses(do_import(target, data)) == {recording.run_id: importer.IMPORTED}
    with TestClient(create_app(target, Settings(api_key=TEST_KEY))) as other:
        imported = Recording.fetch(
            recording.run_id, "http://testserver", api_key=TEST_KEY, client=other
        )
    assert imported.steps[0].redacted == recording.steps[0].redacted
    assert A.TOOL_ARGS in imported.steps[0].redacted
    agentflight.shutdown()
    with agentflight.replay(imported), pytest.raises(RedactedInputError, match="step 0"):
        lookup("abc-key", "delhi")


def test_imported_parent_link_renders_in_viewer(engine: Engine, source: Engine) -> None:
    assert do_import(engine, family(source)).ok
    ui = TestClient(create_app(engine, Settings(auth_disabled=True)), follow_redirects=False)
    page = ui.get(f"/ui/runs/{C_RUN}")
    assert page.status_code == 200
    assert f"/ui/runs/{P_RUN}" in page.text
    parent = ui.get(f"/ui/runs/{P_RUN}")
    assert f"/ui/runs/{C_RUN}" in parent.text  # listed as a sub-agent run


def _round_trip(first: Engine, second: Engine, third: Engine) -> None:
    family(first)
    data = export_bytes(first, [P_RUN, C_RUN, R_RUN])
    assert do_import(second, data).ok
    again = export_bytes(second, [P_RUN, C_RUN, R_RUN])
    assert do_import(third, again).ok
    final = export_bytes(third, [P_RUN, C_RUN, R_RUN])

    def run_lines(blob: bytes) -> list[dict[str, Any]]:
        return [d for d in lines(blob) if d["type"] == "run"]

    assert run_lines(data) == run_lines(again) == run_lines(final)
    for run_id in (P_RUN, C_RUN, R_RUN):
        assert hash_of(first, run_id) == hash_of(second, run_id) == hash_of(third, run_id)


@pytest.mark.skipif(not PG, reason="needs AGENTFLIGHT_TEST_DATABASE_URL (Postgres)")
def test_sqlite_postgres_round_trip_hash_stable(engine: Engine, tmp_path: Path) -> None:
    a = new_engine(f"sqlite:///{tmp_path / 'a.db'}")
    c = new_engine(f"sqlite:///{tmp_path / 'c.db'}")
    _round_trip(a, engine, c)  # SQLite -> Postgres -> SQLite


@pytest.mark.skipif(not PG, reason="needs AGENTFLIGHT_TEST_DATABASE_URL (Postgres)")
def test_postgres_sqlite_round_trip_hash_stable(engine: Engine, tmp_path: Path) -> None:
    b = new_engine(f"sqlite:///{tmp_path / 'b.db'}")
    third = new_engine(f"sqlite:///{tmp_path / 'third.db'}")
    _round_trip(engine, b, third)  # Postgres -> SQLite -> SQLite


def test_sqlite_to_sqlite_round_trip_hash_stable(tmp_path: Path) -> None:
    engines = [new_engine(f"sqlite:///{tmp_path / f'{n}.db'}") for n in "xyz"]
    _round_trip(*engines)


# --- the review's requirements -------------------------------------------------------------


def _with_span_ids_of(owner: str, run_id: str, results: list[str]) -> list[SpanIn]:
    out = run_spans(run_id, results)
    for s in out:
        s["span_id"] = owner[:8] + s["span_id"][8:]
        if s.get("parent_span_id"):
            s["parent_span_id"] = owner[:8] + s["parent_span_id"][8:]
    return [SpanIn(**s) for s in out]


def test_events_primary_key_allows_a_span_id_in_two_runs_so_import_checks(
    engine: Engine, source: Engine
) -> None:
    """The events key is (span_id, run_id): the database alone stores a span id under a
    second run. Import refuses such a run instead (and never upserts over the other)."""
    store(engine, X_RUN, ["mine"])
    reused = X_RUN[:8] + "00000002"
    with session_factory(engine)() as session:
        service.ingest_spans(session, _with_span_ids_of(X_RUN, C_RUN, ["dup"]))
        owners = set(session.scalars(select(Event.run_id).where(Event.span_id == reused)))
        assert owners == {X_RUN, C_RUN}  # what the primary key allows
        service.delete_run(session, C_RUN)
    # a bundle whose run reuses X_RUN's span ids under P_RUN
    with session_factory(source)() as session:
        service.ingest_spans(session, _with_span_ids_of(X_RUN, P_RUN, ["theirs"]))
    store(source, C_RUN, ["unrelated"])
    before = hash_of(engine, X_RUN)
    report = do_import(engine, export_bytes(source, [P_RUN, C_RUN]))
    by_id = {r.run_id: r for r in report.runs}
    assert by_id[P_RUN].status == importer.REFUSED
    assert f"already stored under run {X_RUN}" in str(by_id[P_RUN].reason)
    assert by_id[C_RUN].status == importer.IMPORTED
    assert hash_of(engine, X_RUN) == before and run_ids(engine) == {X_RUN, C_RUN}
    assert statuses(do_import(engine, export_bytes(source, [P_RUN]), dry_run=True)) == {
        P_RUN: importer.REFUSED
    }


def test_a_remapped_copy_may_share_span_ids_with_its_original(
    engine: Engine, source: Engine
) -> None:
    store(source, P_RUN, ["one", "two"])
    store(engine, P_RUN, ["one", "older copy"])  # the same run, exported earlier
    data = export_bytes(source, [P_RUN])
    assert statuses(do_import(engine, data)) == {P_RUN: importer.CONFLICT}
    remapped = do_import(engine, data, on_conflict="remap")
    assert statuses(remapped) == {P_RUN: importer.REMAPPED}  # a copy of P_RUN: allowed
    # and the original, imported into a server that only has the copy
    other = new_engine()
    assert do_import(other, data, on_conflict="remap").ok
    assert statuses(do_import(other, data)) == {P_RUN: importer.IMPORTED}


def test_import_never_trusts_the_run_line(engine: Engine, source: Engine) -> None:
    """A run line that disagrees with its events doesn't refuse the run: the values
    recomputed from the events are stored, and the report lists each difference."""
    data = family(source)
    with session_factory(source)() as session:
        truth = export.run_row(session.get(Run, P_RUN))  # type: ignore[arg-type]

    def lie(field: str, value: Any) -> Any:
        def change(doc: dict[str, Any]) -> None:
            if doc["type"] == "run" and doc["run"]["id"] == P_RUN:
                doc["run"][field] = value

        return change

    for field, value in [
        ("status", "error"),
        ("name", "renamed"),
        ("metadata", {"team": "b"}),
        ("parent_run_id", X_RUN),
        ("dropped_spans", 5),
        ("end_time_ns", 1),
        ("start_time_ns", 123),
    ]:
        report = do_import(engine, rewrite(data, lie(field, value)), dry_run=True)
        by_id = {r.run_id: r for r in report.runs}
        assert by_id[P_RUN].status == importer.IMPORTED, field
        assert by_id[P_RUN].adjustments == [
            {"field": field, "bundle": value, "recomputed": truth[field]}
        ]
        assert by_id[C_RUN].status == importer.IMPORTED and by_id[C_RUN].adjustments == []

    # written: the recomputed values are stored, the same as importing the true line
    report = do_import(engine, rewrite(data, lie("status", "error")))
    assert report.ok and report.to_dict()["runs"][0]["adjustments"][0]["field"] == "status"
    with session_factory(engine)() as session:
        assert export.run_row(session.get(Run, P_RUN))["status"] == truth["status"]  # type: ignore[arg-type]
    assert hash_of(engine, P_RUN) == run_hashes(data)[P_RUN]

    def kind_lie(doc: dict[str, Any]) -> None:
        if doc["type"] == "event" and doc["event"]["kind"] == A.TOOL:
            doc["event"]["kind"] = A.LLM  # would count as an LLM call

    report = do_import(engine, rewrite(data, kind_lie), dry_run=True)
    assert all(r.status == importer.REFUSED for r in report.runs)
    assert "kind doesn't match" in str(report.runs[0].reason)


def test_import_abandoned_run_uses_recomputed_values_and_reports_diff(
    engine: Engine, source: Engine
) -> None:
    """An abandoned run (still running, not seen for long) imports as such; a bundle whose
    run line carries a time-derived status ("abandoned") or a status a different
    derivation gave ("unknown") is imported with the recomputed one, and the report says
    so."""
    spans_ = run_spans(P_RUN, ["one"])
    spans_[0]["end_time_ns"] = None  # the run span never ended
    with session_factory(source)() as session:
        service.ingest_spans(session, [SpanIn(**s) for s in spans_])
        run = session.get(Run, P_RUN)
        assert run is not None
        run.last_seen_ns = 1_000_000_000  # 1970: long abandoned
        session.commit()
    data = export_bytes(source, [P_RUN])
    assert lines(data)[1]["run"]["status"] == "running"
    report = do_import(engine, data)
    assert statuses(report) == {P_RUN: importer.IMPORTED}
    assert report.runs[0].adjustments == []
    settings = Settings(auth_disabled=True)
    with session_factory(engine)() as session:
        stored = session.get(Run, P_RUN)
        assert stored is not None and stored.last_seen_ns == 1_000_000_000
        cutoff = settings.abandoned_before_ns(time.time_ns())
        assert service.shown_status(stored, cutoff) == "abandoned"

    for status in ("abandoned", "unknown"):

        def say(doc: dict[str, Any], status: str = status) -> None:
            if doc["type"] == "run":
                doc["run"]["status"] = status

        other = new_engine()
        try:
            report = do_import(other, rewrite(data, say))
            assert statuses(report) == {P_RUN: importer.IMPORTED}
            assert report.runs[0].adjustments == [
                {"field": "status", "bundle": status, "recomputed": "running"}
            ]
            with session_factory(other)() as session:
                assert session.get(Run, P_RUN).status == "running"  # type: ignore[union-attr]
        finally:
            other.dispose()


def test_import_unique_key_failure_says_to_retry(
    engine: Engine, source: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unique-key error (e.g. an ingest storing the same run meanwhile) fails only that
    run, rolled back, and the reason says it can be imported again."""
    data = family(source)
    real = service.recompute_totals

    def colliding(session: Any, ids: list[str]) -> None:
        if C_RUN in ids:
            raise IntegrityError("INSERT INTO runs", {}, Exception("UNIQUE constraint failed"))
        real(session, ids)

    monkeypatch.setattr(service, "recompute_totals", colliding)
    report = do_import(engine, data)
    assert report.runs[1].status == importer.FAILED
    assert report.runs[1].reason == (
        "the database refused it (Exception); rolled back, nothing of this run was written, "
        "so it can be imported again: retry the import (a concurrent write may have stored "
        "the same run or span)"
    )
    assert run_ids(engine) == {P_RUN, R_RUN}
    monkeypatch.setattr(service, "recompute_totals", real)
    again = do_import(engine, data)  # the retry imports it
    assert again.runs[1].status == importer.IMPORTED
    assert run_ids(engine) == {P_RUN, C_RUN, R_RUN}


def test_import_one_transaction_per_run(
    engine: Engine, source: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = family(source)
    real = service.recompute_totals

    def failing(session: Any, ids: list[str]) -> None:
        if C_RUN in ids:
            raise OperationalError("UPDATE runs", {}, Exception("disk I/O error"))
        real(session, ids)

    monkeypatch.setattr(service, "recompute_totals", failing)
    report = do_import(engine, data)
    assert statuses(report) == {
        P_RUN: importer.IMPORTED,
        C_RUN: importer.FAILED,
        R_RUN: importer.IMPORTED,
    }
    reason = str(report.runs[1].reason)
    assert reason.startswith("the database refused it (Exception); rolled back")
    assert "retry the import" in reason and "concurrent write" not in reason
    assert run_ids(engine) == {P_RUN, R_RUN}
    with session_factory(engine)() as session:
        assert session.scalar(select(Event.run_id).where(Event.run_id == C_RUN)) is None
    # --atomic: all or nothing
    monkeypatch.setattr(service, "recompute_totals", real)
    other = new_engine()
    store(other, R_RUN, ["different"])
    atomic = do_import(other, data, atomic=True)
    assert not atomic.ok and statuses(atomic)[R_RUN] == importer.CONFLICT
    assert statuses(atomic)[P_RUN] == importer.SKIPPED
    assert "rolled back" in str(atomic.runs[0].reason)
    assert run_ids(other) == {R_RUN}
    assert do_import(new_engine(), data, atomic=True).ok


def test_import_fail_mode_stops_at_the_first_stored_id(engine: Engine, source: Engine) -> None:
    data = family(source)
    store(engine, C_RUN, ["child"])  # identical or not, fail stops
    report = do_import(engine, data, on_conflict="fail")
    assert statuses(report) == {
        P_RUN: importer.IMPORTED,
        C_RUN: importer.CONFLICT,
        R_RUN: importer.SKIPPED,
    }
    assert f"stopped at run {C_RUN}" in str(report.runs[2].reason)


def test_dangling_parent_and_replay_source_are_kept(engine: Engine, source: Engine) -> None:
    store(source, C_RUN, ["child"], **{A.RUN_PARENT_RUN_ID: X_RUN})
    store(source, R_RUN, ["one"], **{A.REPLAY_SOURCE_RUN: X_RUN})
    assert do_import(engine, export_bytes(source, [C_RUN, R_RUN])).ok
    with session_factory(engine)() as session:
        assert session.get(Run, C_RUN).parent_run_id == X_RUN  # type: ignore[union-attr]
        assert session.get(Run, X_RUN) is None
    assert root_attrs(engine, R_RUN)[A.REPLAY_SOURCE_RUN] == X_RUN


def test_import_marks_provenance_outside_the_content_hash(engine: Engine, source: Engine) -> None:
    data = family(source)
    report = do_import(engine, data)
    attrs = root_attrs(engine, P_RUN)
    assert attrs[A.IMPORT_BUNDLE_ID] == report.bundle_id
    assert isinstance(attrs[A.IMPORT_IMPORTED_AT], int)
    assert A.IMPORT_ORIGINAL_RUN_ID not in attrs  # only when remapped
    assert hash_of(engine, P_RUN) == lines(data)[1]["content_sha256"]
    assert redaction.is_protected(A.IMPORT_BUNDLE_ID)
    # exported again, the provenance travels but the hash doesn't change
    again = export_bytes(engine, [P_RUN])
    assert A.IMPORT_BUNDLE_ID.encode() in again
    assert lines(again)[1]["content_sha256"] == lines(data)[1]["content_sha256"]


def test_cli_import(
    source: Engine,
    file_engine: Engine,
    cli_db: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = family(source)
    path = tmp_path / "b.afb.jsonl.gz"
    path.write_bytes(gzip.compress(data))
    assert main(["import", str(path), "--url", cli_db]) == 0
    out = capsys.readouterr()
    assert out.out.count("imported") == 3 and "3 imported" in out.err
    assert run_ids(file_engine) == {P_RUN, C_RUN, R_RUN}
    # stdin, a second time: unchanged
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(data)))
    assert main(["import", "-", "--url", cli_db]) == 0
    assert "3 unchanged" in capsys.readouterr().err
    # a conflict: exit 1
    with session_factory(file_engine)() as session:
        service.delete_run(session, C_RUN)
    store(file_engine, C_RUN, ["other"])
    assert main(["import", str(path), "--url", cli_db]) == 1
    assert "conflict  " + C_RUN in capsys.readouterr().out
    assert main(["import", str(path), "--url", cli_db, "--max-runs", "2"]) == 2
    assert "run cap" in capsys.readouterr().err
    assert main(["import", str(tmp_path / "missing"), "--url", cli_db]) == 2


def test_import_settings() -> None:
    s = Settings()
    assert (s.max_import_bytes, s.max_import_runs) == (128 * 2**20, 500)
    for field in ("max_import_bytes", "max_import_runs"):
        with pytest.raises(RuntimeError, match="must be positive"):
            Settings(api_key=TEST_KEY, **{field: 0}).validate()
    os.environ.get("AGENTFLIGHT_MAX_IMPORT_BYTES")  # read by Settings.from_env


def test_import_api_report(engine: Engine, source: Engine) -> None:
    data = family(source)
    with importer_app(engine) as c:
        resp = c.post(
            "/v1/import",
            content=gzip.compress(data),
            headers={"Authorization": f"Bearer {TEST_KEY}", "Content-Type": "application/gzip"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True and body["counts"] == {"imported": 3}
        assert body["bundle_id"] == lines(data)[0]["bundle_id"]
        assert post(c, data, on_conflict="nope").status_code == 422
        assert post(c, b"not a bundle\n").status_code == 400


# --- review 2: provenance keys, the upload spill, 503 and one import at a time -------------


def test_ingest_strips_client_sent_import_attributes(engine: Engine) -> None:
    c = TestClient(create_app(engine, Settings(auth_disabled=True)))
    forged = run_spans(P_RUN, ["one"])
    forged[0]["attributes"].update(
        {
            A.IMPORT_BUNDLE_ID: "forged",
            A.IMPORT_ORIGINAL_RUN_ID: X_RUN,
            "agentflight.import.anything": "a secret past redaction",
        }
    )
    forged[1]["attributes"][A.IMPORT_IMPORTED_AT] = 1
    resp = c.post("/v1/spans", json={"spans": forged})
    assert resp.status_code == 202
    assert resp.json()["stripped_attributes"] == 4
    assert resp.json()["accepted"] == len(forged)
    with session_factory(engine)() as session:
        for event in session.scalars(select(Event).where(Event.run_id == P_RUN)):
            assert not any(k.startswith("agentflight.import.") for k in event.attributes)
    clean = c.post("/v1/spans", json={"spans": run_spans(C_RUN, ["two"])})
    assert clean.json()["stripped_attributes"] == 0
    otlp_body = {
        "resourceSpans": [
            {
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": R_RUN,
                                "spanId": "2" * 16,
                                "name": "otlp root",
                                "startTimeUnixNano": "100",
                                "endTimeUnixNano": "200",
                                "attributes": [
                                    {
                                        "key": A.IMPORT_BUNDLE_ID,
                                        "value": {"stringValue": "forged"},
                                    },
                                    {"key": "keep", "value": {"stringValue": "me"}},
                                ],
                            }
                        ]
                    }
                ]
            }
        ]
    }
    assert c.post("/v1/traces", json=otlp_body).status_code == 200
    attrs = root_attrs(engine, R_RUN)
    assert A.IMPORT_BUNDLE_ID not in attrs and attrs["keep"] == "me"


def test_import_discards_import_attributes_found_in_a_bundle(
    engine: Engine, source: Engine
) -> None:
    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])

    def forge(doc: dict[str, Any]) -> None:
        if doc["type"] == "event":
            doc["event"]["attributes"].update(
                {
                    A.IMPORT_BUNDLE_ID: "forged",
                    A.IMPORT_ORIGINAL_RUN_ID: X_RUN,
                    "agentflight.import.other": "x",
                }
            )

    forged = rewrite(data, forge)
    report = do_import(engine, forged)
    assert statuses(report) == {P_RUN: importer.IMPORTED}
    with session_factory(engine)() as session:
        events = list(session.scalars(select(Event).where(Event.run_id == P_RUN)))
    for event in events:
        mine = {k: v for k, v in event.attributes.items() if k.startswith("agentflight.import.")}
        if event.kind == A.RUN:  # only what this import wrote
            assert set(mine) == {A.IMPORT_BUNDLE_ID, A.IMPORT_IMPORTED_AT}
            assert mine[A.IMPORT_BUNDLE_ID] == report.bundle_id
            assert isinstance(mine[A.IMPORT_IMPORTED_AT], int)
        else:
            assert mine == {}
    # "agentflight.import.other" was part of the bundle's content hash, the three named
    # keys weren't: the stored copy hashes like the bundle without "other"
    assert hash_of(engine, P_RUN) == run_hashes(data)[P_RUN]
    assert run_hashes(forged)[P_RUN] != run_hashes(data)[P_RUN]


@pytest.fixture
def upload_spill(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Spill files opened for an import's input (stdin, the HTTP body), in tmp_path/tmp."""
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    opened: list[Any] = []
    real = export.spill_file

    def recording() -> Any:
        fh = real()
        opened.append(fh)
        return fh

    monkeypatch.setattr(export, "spill_file", recording)
    return opened


def test_import_upload_spill_is_owner_only_unnamed_bounded_and_removed(
    engine: Engine, source: Engine, upload_spill: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])
    tmp = Path(tempfile.gettempdir())
    seen: list[tuple[int, int]] = []
    real_import = importer.import_bundle

    def inspecting(sessions: Any, src: importer.Source, **kw: Any) -> Any:
        assert isinstance(src, importer.SpooledSource)  # held between pass 1 and pass 2
        st = os.fstat(src.fh.fileno())
        seen.append((st.st_mode & 0o777, st.st_nlink))
        assert list(tmp.iterdir()) == []  # unnamed: nothing in the directory
        return real_import(sessions, src, **kw)

    monkeypatch.setattr(importer, "import_bundle", inspecting)
    old = os.umask(0)  # even with a permissive umask
    try:
        with importer_app(engine, max_body_bytes=64 * 1024) as c:
            assert post(c, data, dry_run="true").status_code == 200  # success
            assert post(c, data[:-40]).status_code == 400  # refused (truncated)
            big = data + b"\n" * (64 * 1024)
            # bounded by AGENTFLIGHT_MAX_BODY_BYTES: refused from Content-Length before a
            # spill file is opened, and counted while copying as well
            assert post(c, big).status_code == 413

            def boom(*a: Any, **k: Any) -> Any:
                raise RuntimeError("the import crashed")

            monkeypatch.setattr(importer, "import_bundle", boom)
            c2 = TestClient(c.app, raise_server_exceptions=False)
            assert post(c2, data).status_code == 500  # any failure
    finally:
        os.umask(old)
    assert seen and all(s == (0o600, 0) for s in seen)
    assert len(upload_spill) == 3 and all(fh.closed for fh in upload_spill)
    assert list(tmp.iterdir()) == []
    # the CLI's stdin copy: same file, bounded by --max-bytes, closed when refused
    upload_spill.clear()
    with pytest.raises(importer.ImportRefused, match="decompressed size cap"):
        importer.SpooledSource.copy(io.BytesIO(data), max_bytes=100)
    assert len(upload_spill) == 1 and upload_spill[0].closed


def test_import_spill_file_does_not_outlive_a_crash(tmp_path: Path) -> None:
    """The held upload is an unnamed file: a killed importer leaves nothing behind."""
    import signal
    import subprocess
    import sys

    tmp = tmp_path / "tmp"
    tmp.mkdir()
    code = (
        "import io, os, sys, tempfile\n"
        f"tempfile.tempdir = {str(tmp)!r}\n"
        "from agentflight.server import importer\n"
        "src = importer.SpooledSource.copy(io.BytesIO(b'x' * 100000), max_bytes=10**6)\n"
        "print(os.readlink(f'/proc/self/fd/{src.fh.fileno()}'), flush=True)\n"
        "sys.stdin.read()\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        target = proc.stdout.readline().strip()
        assert target.endswith("(deleted)") or "#" in target  # O_TMPFILE or unlinked
        assert list(tmp.iterdir()) == []
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait()
    assert list(tmp.iterdir()) == []


def test_ingest_returns_503_with_retry_after_when_sqlite_is_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import event as sa_event

    path = tmp_path / "locked.db"
    engine = make_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    sa_event.listen(engine, "connect", lambda conn, _r: conn.execute("PRAGMA busy_timeout = 100"))
    c = TestClient(create_app(engine, Settings(auth_disabled=True)))
    import sqlite3

    holder = sqlite3.connect(path, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")  # another writer (an import) holds the lock
        resp = c.post("/v1/spans", json={"spans": run_spans(P_RUN, ["one"])})
        assert resp.status_code == 503
        assert resp.headers["Retry-After"] == "2"
        assert "locked" in resp.json()["detail"]
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert c.post("/v1/spans", json={"spans": run_spans(P_RUN, ["one"])}).status_code == 202

    def broken(*a: Any, **k: Any) -> Any:  # any other database error is still a 500
        raise OperationalError("INSERT", {}, Exception("disk I/O error"))

    monkeypatch.setattr(service, "ingest_spans", broken)
    c500 = TestClient(c.app, raise_server_exceptions=False)
    assert c500.post("/v1/spans", json={"spans": run_spans(C_RUN, ["x"])}).status_code == 500
    engine.dispose()


def test_one_import_at_a_time_second_gets_429(
    engine: Engine, source: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    started, release = threading.Event(), threading.Event()
    real_import = importer.import_bundle

    def slow(*a: Any, **k: Any) -> Any:
        started.set()
        assert release.wait(10)
        return real_import(*a, **k)

    monkeypatch.setattr(importer, "import_bundle", slow)
    with importer_app(engine) as c:
        first: list[Any] = []
        t = threading.Thread(target=lambda: first.append(post(c, data)))
        t.start()
        try:
            assert started.wait(10)
            second = post(c, data, dry_run="true")
            assert second.status_code == 429
            assert second.headers["Retry-After"] == "5"
            assert "another import" in second.json()["detail"]
        finally:
            release.set()
            t.join(10)
        assert first[0].status_code == 200
        monkeypatch.setattr(importer, "import_bundle", real_import)
        assert post(c, data).status_code == 200  # free again (unchanged)


def test_span_clash_check_runs_inside_the_write_transaction(engine: Engine, source: Engine) -> None:
    from sqlalchemy import event as sa_event

    store(source, P_RUN, ["one", "two"])
    data = export_bytes(source, [P_RUN])
    log: list[str] = []

    def statement(conn: Any, cursor: Any, sql: str, *a: Any) -> None:
        log.append(" ".join(sql.split())[:60])

    sa_event.listen(engine, "before_cursor_execute", statement)
    sa_event.listen(engine, "commit", lambda conn: log.append("COMMIT"))
    sa_event.listen(engine, "rollback", lambda conn: log.append("ROLLBACK"))
    try:
        assert do_import(engine, data).ok
    finally:
        sa_event.remove(engine, "before_cursor_execute", statement)
    first_write = next(i for i, s in enumerate(log) if s.startswith("INSERT INTO runs"))
    clash = next(
        i
        for i, s in enumerate(log)
        if s.startswith("SELECT events.span_id, events.run_id") and i > first_write
    )
    commit = log.index("COMMIT", first_write)
    assert first_write < clash < commit
    assert not {"COMMIT", "ROLLBACK"} & set(log[first_write:clash])
    assert any(s.startswith("INSERT INTO events") for s in log[first_write:clash])
    if PG:  # imports also exclude each other on Postgres until the commit
        lock = next(i for i, s in enumerate(log) if "pg_advisory_xact_lock" in s)
        assert lock < first_write
        assert not {"COMMIT", "ROLLBACK"} & set(log[lock:first_write])
