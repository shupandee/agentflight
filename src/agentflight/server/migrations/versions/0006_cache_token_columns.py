"""events/runs.tokens_cache_read, tokens_cache_write: cached-input sub-counts

New nullable BIGINT columns on ``events`` (copied from the span attributes
``agentflight.llm.cache_read_tokens`` / ``agentflight.llm.cache_write_tokens`` of ``llm``
events) and on ``runs`` (their sums). NULL means not recorded, never 0: a value is only
copied when the attribute is a non-negative JSON integer, the same rule ingest applies.

The backfill runs in batches, each its own short transaction (autocommit block): events in
primary-key order, ``BATCH`` rows per UPDATE, then run totals ``RUN_BATCH`` runs per
UPDATE. On SQLite the write lock is held only for one batch at a time, so a server writing
to the same database (ingest waits up to its 5 s busy timeout) gets in between batches, and
in WAL mode readers are never blocked. A backfill interrupted part way is safe to re-run.

Frozen from the first release that contains it: change the schema again in 0007 or later,
never by editing this file.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-30
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

COLUMNS = ("tokens_cache_read", "tokens_cache_write")
KEYS = {
    "tokens_cache_read": "agentflight.llm.cache_read_tokens",
    "tokens_cache_write": "agentflight.llm.cache_write_tokens",
}
logger = logging.getLogger("agentflight.migrations.0006")

BATCH = 5000  # events per UPDATE (one short transaction each)
RUN_BATCH = 500  # runs per totals UPDATE

events = sa.table("events", sa.column("run_id", sa.String), sa.column("span_id", sa.String))
runs = sa.table("runs", sa.column("id", sa.String))


def _extract_sqlite(key: str) -> str:
    path = f"'$.\"{key}\"'"
    return (
        f"CASE WHEN json_type(attributes, {path}) = 'integer' "
        f"AND json_extract(attributes, {path}) BETWEEN 0 AND 9223372036854775807 "
        f"THEN json_extract(attributes, {path}) END"
    )


def _extract_postgres(key: str) -> str:
    # JSONB numbers keep their text form: "12" is an integer, "12.0" / "1e3" are not.
    # 18 digits always fit a BIGINT.
    return (
        f"CASE WHEN jsonb_typeof(attributes -> '{key}') = 'number' "
        f"AND (attributes ->> '{key}') ~ '^[0-9]{{1,18}}$' "
        f"THEN (attributes ->> '{key}')::bigint END"
    )


def _has_key(dialect: str) -> str:
    if dialect == "postgresql":
        return " OR ".join(f"attributes ? '{k}'" for k in KEYS.values())
    return " OR ".join(f"json_type(attributes, '$.\"{k}\"') IS NOT NULL" for k in KEYS.values())


def _event_bounds(conn: sa.Connection, after: tuple[str, str] | None) -> tuple[str, str] | None:
    """The primary key ``BATCH`` rows after ``after`` (or the last row), from the index."""
    # Primary-key order (span_id, run_id), so both the scan and the UPDATE use its index.
    query = sa.select(events.c.span_id, events.c.run_id).order_by(events.c.span_id, events.c.run_id)
    if after is not None:
        query = query.where(sa.tuple_(events.c.span_id, events.c.run_id) > after)
    row = conn.execute(query.offset(BATCH - 1).limit(1)).first()
    if row is not None:
        return (row[0], row[1])
    last = conn.execute(
        sa.select(events.c.span_id, events.c.run_id)
        .order_by(events.c.span_id.desc(), events.c.run_id.desc())
        .limit(1)
    ).first()
    if last is None or (after is not None and (last[0], last[1]) <= after):
        return None
    return (last[0], last[1])


def backfill_events(conn: sa.Connection, on_batch: Callable[[float], None] | None = None) -> int:
    """Copy the cache sub-counts of ``llm`` events into columns, one batch per transaction.
    Returns the number of batches. ``on_batch`` gets each UPDATE's duration in seconds."""
    dialect = conn.dialect.name
    extract = _extract_postgres if dialect == "postgresql" else _extract_sqlite
    sets = ", ".join(f"{col} = {extract(KEYS[col])}" for col in COLUMNS)
    where_range = "(span_id, run_id) <= (:hi_span, :hi_run)"
    sql_first = sa.text(
        f"UPDATE events SET {sets} WHERE kind = 'llm' AND ({_has_key(dialect)}) AND {where_range}"
    )
    sql_next = sa.text(
        f"UPDATE events SET {sets} WHERE kind = 'llm' AND ({_has_key(dialect)}) "
        f"AND (span_id, run_id) > (:lo_span, :lo_run) AND {where_range}"
    )
    after: tuple[str, str] | None = None
    batches = 0
    while True:
        hi = _event_bounds(conn, after)
        if hi is None:
            return batches
        params = {"hi_span": hi[0], "hi_run": hi[1]}
        started = time.perf_counter()
        if after is None:
            conn.execute(sql_first, params)
        else:
            conn.execute(sql_next, {**params, "lo_span": after[0], "lo_run": after[1]})
        elapsed = time.perf_counter() - started
        logger.debug("events batch %d: %.1f ms", batches, elapsed * 1000)
        if on_batch is not None:
            on_batch(elapsed)
        batches += 1
        after = hi


def backfill_runs(conn: sa.Connection, on_batch: Callable[[float], None] | None = None) -> int:
    """Recompute the runs' cache totals from their events, ``RUN_BATCH`` runs per UPDATE."""
    sets = ", ".join(
        f"{col} = (SELECT SUM(e.{col}) FROM events e WHERE e.run_id = runs.id)" for col in COLUMNS
    )
    sql = sa.text(f"UPDATE runs SET {sets} WHERE id > :lo AND id <= :hi")
    after = ""
    batches = 0
    while True:
        ids = conn.execute(
            sa.select(runs.c.id).where(runs.c.id > after).order_by(runs.c.id).limit(RUN_BATCH)
        ).all()
        if not ids:
            return batches
        hi = ids[-1][0]
        started = time.perf_counter()
        conn.execute(sql, {"lo": after, "hi": hi})
        elapsed = time.perf_counter() - started
        logger.debug("runs batch %d: %.1f ms", batches, elapsed * 1000)
        if on_batch is not None:
            on_batch(elapsed)
        batches += 1
        after = hi


def upgrade() -> None:
    for table in ("events", "runs"):
        with op.batch_alter_table(table) as batch:
            for col in COLUMNS:
                batch.add_column(sa.Column(col, sa.BigInteger(), nullable=True))
    # Each statement commits on its own, so no single transaction (or SQLite write lock)
    # spans the whole backfill.
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        started = time.perf_counter()
        batches = backfill_events(conn)
        run_batches = backfill_runs(conn)
        logger.info(
            "0006 backfill: %d event batches of %d, %d run batches of %d, %.1f s",
            batches,
            BATCH,
            run_batches,
            RUN_BATCH,
            time.perf_counter() - started,
        )


def downgrade() -> None:
    for table in ("runs", "events"):
        with op.batch_alter_table(table) as batch:
            for col in COLUMNS:
                batch.drop_column(col)
