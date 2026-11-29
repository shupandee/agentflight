"""SQLite database files use WAL mode, so a long read doesn't block recording."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError

from agentflight.server.db import make_engine
from agentflight.server.models import Base


def _mode(engine: Engine) -> str:
    with engine.connect() as conn:
        return str(conn.exec_driver_sql("PRAGMA journal_mode").scalar())


def _engine(path: Path) -> Engine:
    engine = make_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    return engine


def test_sqlite_files_default_to_wal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENTFLIGHT_SQLITE_JOURNAL_MODE", raising=False)
    engine = _engine(tmp_path / "a.db")
    assert _mode(engine) == "wal"
    engine.dispose()
    monkeypatch.setenv("AGENTFLIGHT_SQLITE_JOURNAL_MODE", "DELETE")
    engine = make_engine(f"sqlite:///{tmp_path / 'a.db'}")  # switched back on connect
    assert _mode(engine) == "delete"
    engine.dispose()
    monkeypatch.setenv("AGENTFLIGHT_SQLITE_JOURNAL_MODE", "off")
    with pytest.raises(RuntimeError, match="AGENTFLIGHT_SQLITE_JOURNAL_MODE must be one of"):
        make_engine(f"sqlite:///{tmp_path / 'a.db'}")
    memory = make_engine("sqlite://")  # in-memory databases are left alone (and no error)
    assert _mode(memory) == "memory"


def test_an_existing_database_is_converted_on_first_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as old:  # a database from before WAL was the default
        old.execute("PRAGMA journal_mode=DELETE")
        old.execute("CREATE TABLE t (x INTEGER)")
        old.execute("INSERT INTO t VALUES (1)")
    old.close()
    monkeypatch.delenv("AGENTFLIGHT_SQLITE_JOURNAL_MODE", raising=False)
    engine = make_engine(f"sqlite:///{path}")
    assert _mode(engine) == "wal"
    engine.dispose()
    with sqlite3.connect(path) as again:  # stored in the file: stays WAL, data intact
        assert again.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert again.execute("SELECT x FROM t").fetchall() == [(1,)]
    again.close()


@pytest.mark.parametrize("mode", ["wal", "delete"])
def test_a_write_during_a_read_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """What an export's per-run read transaction does to ingest: in WAL mode the write
    commits at once; with a rollback journal it waits for the reader, then fails."""
    monkeypatch.setenv("AGENTFLIGHT_SQLITE_JOURNAL_MODE", mode)
    engine = _engine(tmp_path / "b.db")
    with engine.connect() as reader:
        reader.exec_driver_sql("BEGIN")
        assert reader.execute(text("SELECT count(*) FROM runs")).scalar() == 0
        with engine.connect() as writer:
            writer.exec_driver_sql("PRAGMA busy_timeout = 200")
            insert = text("INSERT INTO runs (id, status, metadata) VALUES (:id, 'ok', '{}')")
            writer.execute(insert, {"id": "a" * 32})
            if mode == "wal":
                writer.commit()
            else:
                with pytest.raises(OperationalError, match="database is locked"):
                    writer.commit()
        # the reader keeps its snapshot either way
        assert reader.execute(text("SELECT count(*) FROM runs")).scalar() == 0
        reader.rollback()
    engine.dispose()
