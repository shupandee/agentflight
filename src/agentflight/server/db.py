"""Engine/session setup. Postgres in production, SQLite for tests and local hacking."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

DEFAULT_URL = "sqlite:///./agentflight.db"
# SQLite journal mode for database files. WAL lets the server keep recording while a run
# is read (an export's read transaction, a large run page); with a rollback journal a
# writer waits for every reader, up to the 5 s busy timeout, then fails.
SQLITE_JOURNAL_MODES = ("wal", "delete", "truncate", "persist")
DEFAULT_SQLITE_JOURNAL_MODE = "wal"


def database_url() -> str:
    return os.environ.get("AGENTFLIGHT_DATABASE_URL", DEFAULT_URL)


def sqlite_journal_mode() -> str:
    """``AGENTFLIGHT_SQLITE_JOURNAL_MODE``: ``wal`` (default) or a rollback journal mode."""
    mode = os.environ.get("AGENTFLIGHT_SQLITE_JOURNAL_MODE", DEFAULT_SQLITE_JOURNAL_MODE)
    mode = mode.strip().lower()
    if mode not in SQLITE_JOURNAL_MODES:
        allowed = ", ".join(SQLITE_JOURNAL_MODES)
        raise RuntimeError(f"AGENTFLIGHT_SQLITE_JOURNAL_MODE must be one of: {allowed}")
    return mode


def _json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def make_engine(url: str | None = None) -> Engine:
    url = url or database_url()
    if url.startswith("sqlite"):
        kwargs: dict[str, object] = {
            "connect_args": {"check_same_thread": False},
            # Database errors are logged; their SQL parameters are recorded payloads.
            "hide_parameters": True,
            # Store characters, not \uXXXX escapes, as Postgres JSONB does: the run diff
            # limit counts characters of stored JSON text the same way on both.
            "json_serializer": _json_dumps,
        }
        in_memory = url in ("sqlite://", "sqlite:///:memory:") or "mode=memory" in url
        if in_memory:
            kwargs["poolclass"] = StaticPool
        journal = None if in_memory else sqlite_journal_mode()
        engine = create_engine(url, **kwargs)

        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            dbapi_conn.execute("PRAGMA foreign_keys=ON")
            if journal is not None:
                # Persistent in the file; set on every connection so a changed setting
                # takes effect. A no-op when the file is already in this mode.
                dbapi_conn.execute(f"PRAGMA journal_mode={journal}")

        return engine
    return create_engine(url, pool_pre_ping=True, hide_parameters=True)


def session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False)


def iter_session(factory: sessionmaker[Session]) -> Iterator[Session]:
    with factory() as session:
        yield session
