"""Import audit items 3 and 5: a copy's span ids must be the same spans, and conflict
reasons describe stored runs only to a key that may read them."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine

from agentflight.server import importer, service
from agentflight.server.db import session_factory
from agentflight.server.schemas import SpanIn
from agentflight.server.settings import parse_api_keys
from tests.test_export import export_bytes
from tests.test_import import (
    IMPORT_KEY,
    P_RUN,
    X_RUN,
    do_import,
    hash_of,
    importer_app,
    new_engine,
    post,
    run_ids,
    run_spans,
    source,
    statuses,
    store,
)

__all__ = ["source"]  # fixture used here

IMPORT_READ_KEY = "import-read-key-0123456789abcdef0123456789"
REVIEW_KEYS = parse_api_keys(f"{IMPORT_KEY}:import,{IMPORT_READ_KEY}:import+read")


def ingest(engine: Engine, spans: list[dict[str, Any]]) -> None:
    with session_factory(engine)() as session:
        service.ingest_spans(session, [SpanIn(**s) for s in spans])


def impostor(run_id: str) -> list[dict[str, Any]]:
    """A run named ``run_id`` with its span ids but different spans."""
    out = run_spans(run_id, ["forged"])
    out[1]["name"] = "tool:other"
    out[1]["start_time_ns"] += 7
    return out


# --- item 3: _span_clash -------------------------------------------------------------------


def test_bundle_naming_a_stored_run_cannot_reuse_its_span_ids_for_other_spans(
    engine: Engine, source: Engine
) -> None:
    """The lineage exemption came from the bundle alone: a bundle that named X_RUN could
    store any spans under X_RUN's span ids with remap. Now the spans must match."""
    store(engine, X_RUN, ["mine"])
    ingest(source, impostor(X_RUN))
    data = export_bytes(source, [X_RUN])
    before = hash_of(engine, X_RUN)
    for dry_run in (True, False):
        report = do_import(engine, data, on_conflict="remap", dry_run=dry_run)
        (outcome,) = report.runs
        assert outcome.status == importer.REFUSED
        assert f"span {X_RUN[:8]}00000002 is already stored under run {X_RUN}" in str(
            outcome.reason
        )
        assert "a copy of this run, as a different span" in str(outcome.reason)
    assert run_ids(engine) == {X_RUN} and hash_of(engine, X_RUN) == before


def test_a_copy_that_kept_recording_still_shares_span_ids(engine: Engine, source: Engine) -> None:
    """The case the exemption is for: the same run exported later (more spans, a result
    changed) is a second copy, sharing the earlier spans' ids."""
    store(engine, P_RUN, ["one"])
    store(source, P_RUN, ["one changed", "two"])
    report = do_import(engine, export_bytes(source, [P_RUN]), on_conflict="remap")
    assert statuses(report) == {P_RUN: importer.REMAPPED}


def test_a_stored_remapped_copy_is_checked_the_same_way(engine: Engine, source: Engine) -> None:
    """The lineage of a stored remapped copy is its original_run_id: a bundle naming that
    id with other spans under the copy's span ids is refused too."""
    store(source, P_RUN, ["one"])
    assert do_import(engine, export_bytes(source, [P_RUN]), on_conflict="remap").ok
    (copy,) = run_ids(engine)  # only the copy is stored here, under its remapped id
    forged = new_engine()
    ingest(forged, impostor(P_RUN))
    report = do_import(engine, export_bytes(forged, [P_RUN]), on_conflict="remap")
    (outcome,) = report.runs
    assert outcome.status == importer.REFUSED
    assert f"already stored under run {copy}, a copy of this run, as a different span" in str(
        outcome.reason
    )
    assert run_ids(engine) == {copy}


# --- item 5: what a conflict reason tells an import-only key -------------------------------


def _conflict(engine: Engine, source: Engine) -> bytes:
    store(source, P_RUN, ["one", "two"])
    store(engine, P_RUN, ["one", "something else"])
    return export_bytes(source, [P_RUN])


def test_conflict_reason_for_import_only_key_says_only_different_content(
    engine: Engine, source: Engine
) -> None:
    data = _conflict(engine, source)
    stored = hash_of(engine, P_RUN)
    with importer_app(engine, scoped_keys=REVIEW_KEYS) as c:
        resp = post(c, data, key=IMPORT_KEY)
        assert resp.status_code == 409
        (run,) = resp.json()["runs"]
        assert run["status"] == importer.CONFLICT
        assert run["reason"] == "stored with different content"
        assert str(stored) not in resp.text and "last_seen" not in resp.text
        # with read permission too, the details are there
        resp = post(c, data, key=IMPORT_READ_KEY)
        (run,) = resp.json()["runs"]
        assert f"stored content_sha256 {stored}" in run["reason"]
        assert "status ok" in run["reason"] and "3 events" in run["reason"]


def test_span_clash_reason_names_the_other_run_only_with_read(
    engine: Engine, source: Engine
) -> None:
    store(engine, X_RUN, ["mine"])
    ingest(source, impostor(X_RUN))
    data = export_bytes(source, [X_RUN])
    with importer_app(engine, scoped_keys=REVIEW_KEYS) as c:
        resp = post(c, data, key=IMPORT_KEY, on_conflict="remap")
        (run,) = resp.json()["runs"]
        assert run["status"] == importer.REFUSED
        assert "already stored under another run" in run["reason"]
        assert f"run {X_RUN}" not in run["reason"]
        resp = post(c, data, key=IMPORT_READ_KEY, on_conflict="remap")
        (run,) = resp.json()["runs"]
        assert f"already stored under run {X_RUN}" in run["reason"]


def test_unrelated_span_clash_reason_for_import_only_key(engine: Engine, source: Engine) -> None:
    store(engine, X_RUN, ["mine"])
    spans = run_spans(P_RUN, ["theirs"])
    for s in spans:  # P_RUN reusing X_RUN's span ids: not a copy at all
        s["span_id"] = X_RUN[:8] + s["span_id"][8:]
        if s.get("parent_span_id"):
            s["parent_span_id"] = X_RUN[:8] + s["parent_span_id"][8:]
    ingest(source, spans)
    with importer_app(engine, scoped_keys=REVIEW_KEYS) as c:
        resp = post(c, export_bytes(source, [P_RUN]), key=IMPORT_KEY)
        (run,) = resp.json()["runs"]
        assert run["status"] == importer.REFUSED
        assert "under another run, which isn't a copy of this run" in run["reason"]
        assert X_RUN not in run["reason"].replace(X_RUN[:8] + "0000000", "")


def test_cli_and_library_keep_full_reasons(engine: Engine, source: Engine) -> None:
    data = _conflict(engine, source)
    (outcome,) = do_import(engine, data).runs
    assert outcome.reason is not None and "stored content_sha256" in outcome.reason
    (brief,) = do_import(engine, data, details=False).runs
    assert brief.reason == "stored with different content"
