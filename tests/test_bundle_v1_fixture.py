"""The committed ``schema_version: 1`` bundles (tests/fixtures/bundle-v1.jsonl and its
gzipped twin) import with the same ``content_sha256`` values on SQLite and Postgres.

``schema_version: 1`` is stable from 0.4.0: a bundle written by 0.4.0 must keep importing
unchanged. The fixtures were written by 0.4.0 (``tests/fixtures/make_bundle_v1.py``) and
are never regenerated; the hashes below are pinned. CI runs this module on SQLite and on
Postgres (``AGENTFLIGHT_TEST_DATABASE_URL``); with a Postgres URL each test also imports
into an in-memory SQLite database and compares the two.
"""

from __future__ import annotations

import gzip
import io
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine

from agentflight import bundle
from agentflight.server import importer
from tests.test_export import export_bytes, lines
from tests.test_import import do_import, hash_of, new_engine, run_ids, statuses

FIXTURES = Path(__file__).resolve().parent / "fixtures"
BUNDLES = ["bundle-v1.jsonl", "bundle-v1.jsonl.gz"]

# content_sha256 of each run, as written by 0.4.0 into both fixtures
EXPECTED = {
    "ecca529c03b752e1f22f304f5ede4458": (
        "8e4324af4e8529329e3d9e073367799e328a6e07fb28cb7d35e39f1d54f37b12"
    ),  # weather-agent (LLM, tool, decision, state change; floats, non-ASCII)
    "45a74b95839f53a4a65a458481c64cdc": (
        "85d0b8dc3b05d1470b0fc3904b3dbd0487385c560dad6519415c64a55d147846"
    ),  # sub-agent run, parent_run_id = weather-agent
    "a6a478298638fcac71512eecc5be072b": (
        "3991f626dac5f36378f3d79443808363d1dc9833fc229b4bb0655fb8d010c539"
    ),  # failing-agent (error status, exception span event)
}


@pytest.fixture
def sqlite() -> Iterator[Engine]:
    engine = new_engine("sqlite://")
    yield engine
    engine.dispose()


def bundle_hashes(data: bytes) -> dict[str, str]:
    records = bundle.read(io.BytesIO(data))
    return {r.data["run"]["id"]: r.data["content_sha256"] for r in records if r.type == "run"}


def import_and_hash(engine: Engine, data: bytes) -> dict[str, str | None]:
    report = do_import(engine, data)
    assert statuses(report) == dict.fromkeys(EXPECTED, importer.IMPORTED), report
    assert run_ids(engine) == set(EXPECTED)
    return {run_id: hash_of(engine, run_id) for run_id in EXPECTED}


@pytest.mark.parametrize("name", BUNDLES)
def test_fixture_is_a_valid_v1_bundle(name: str) -> None:
    data = (FIXTURES / name).read_bytes()
    assert data[:2] == b"\x1f\x8b" if name.endswith(".gz") else data[:1] == b"{"
    header = next(bundle.read(io.BytesIO(data)))
    assert header.type == "header"
    assert header.data["schema_version"] == 1
    assert header.data["agentflight_version"] == "0.4.0"
    assert bundle_hashes(data) == EXPECTED


@pytest.mark.parametrize("name", BUNDLES)
def test_fixture_imports_with_the_same_content_sha256_on_sqlite_and_postgres(
    name: str, engine: Engine, sqlite: Engine
) -> None:
    data = (FIXTURES / name).read_bytes()
    here = import_and_hash(engine, data)  # Postgres in the Postgres suite, else SQLite
    assert here == EXPECTED, engine.dialect.name
    there = import_and_hash(sqlite, data)
    assert there == here  # the same values on both backends
    # A re-export carries the same hashes, and importing the fixture again is a no-op.
    assert bundle_hashes(export_bytes(engine, sorted(EXPECTED))) == EXPECTED
    again = do_import(engine, data)
    assert statuses(again) == dict.fromkeys(EXPECTED, importer.UNCHANGED)


def test_plain_and_gzipped_fixtures_hold_the_same_runs() -> None:
    """Two exports of one database (plain, ``--gzip``): only the header (bundle id, time)
    and so the end record's file sha256 differ."""

    def body(data: bytes) -> list[dict[str, object]]:
        return [d for d in lines(data) if d["type"] in ("run", "event")]

    plain = (FIXTURES / BUNDLES[0]).read_bytes()
    gz = gzip.decompress((FIXTURES / BUNDLES[1]).read_bytes())
    assert body(gz) == body(plain) and len(body(plain)) == 3 + 10
