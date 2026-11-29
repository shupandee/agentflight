"""Run diff for the API and the viewer: server limits, the concurrency gate, and the
worker processes diffs run in.

A whole-run diff is CPU-bound Python (seconds for big runs). Run on a server thread it
would hold the GIL against ingest; measured on one machine, two worst-case diffs pushed
``POST /v1/spans`` p99 from about 11 ms to 561 ms on Postgres
(``docs/benchmarks/diff-ingest-2026-11-29.md``). So by default each diff runs in a worker
process (one per diff slot, started on first use) that opens its own database connection,
loads both runs, diffs them, and sends back the result. Its memory is that process's too.

The gate and the pool are per server process: N server workers allow N x
``AGENTFLIGHT_MAX_CONCURRENT_DIFFS`` diffs at once, and N x the memory.
"""

from __future__ import annotations

import json
import multiprocessing
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from typing import Any

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from agentflight import diff
from agentflight.server import service
from agentflight.server.settings import Settings

RETRY_AFTER_SECONDS = 2


class DiffBusy(RuntimeError):
    """``AGENTFLIGHT_MAX_CONCURRENT_DIFFS`` diffs are already running (429)."""


class DiffFailed(RuntimeError):
    """The worker process running a diff died (for example killed out of memory) (503)."""


class DiffGate:
    """Caps the diffs running at once. Never waits: a request over the cap is refused."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._slots = threading.BoundedSemaphore(limit)

    @contextmanager
    def slot(self) -> Iterator[None]:
        if not self._slots.acquire(blocking=False):
            raise DiffBusy(
                f"{self.limit} run diff(s) already in progress; retry in "
                f"{RETRY_AFTER_SECONDS} seconds"
            )
        try:
            yield
        finally:
            self._slots.release()


def options(settings: Settings, *, payload_diffs: bool = True) -> diff.DiffOptions:
    return diff.DiffOptions(
        max_spans=settings.max_diff_spans,
        max_chars=settings.max_diff_chars,
        payload_diffs=payload_diffs,
    )


def response_json(result: diff.RunDiff) -> bytes:
    """The endpoint's body, encoded as FastAPI's JSONResponse encodes it."""
    return json.dumps(
        result.to_dict(), ensure_ascii=False, allow_nan=False, indent=None, separators=(",", ":")
    ).encode("utf-8")


# --- worker side ------------------------------------------------------------------------

_worker_engines: dict[str, Engine] = {}


def _job(
    url: str,
    base_id: str,
    head_id: str,
    opts: diff.DiffOptions,
    abandoned_before_ns: int | None,
    as_json: bool,
) -> diff.RunDiff | bytes:
    """Runs in a worker process. Exceptions (not found, too large) travel back as is."""
    from agentflight.server.db import make_engine

    engine = _worker_engines.get(url)
    if engine is None:
        engine = _worker_engines[url] = make_engine(url)
    with Session(engine) as session:
        result = service.diff_stored_runs(
            session, base_id, head_id, opts, abandoned_before_ns=abandoned_before_ns
        )
    return response_json(result) if as_json else result


# --- server side ------------------------------------------------------------------------


def _in_memory(engine: Engine) -> bool:
    return engine.url.get_backend_name() == "sqlite" and engine.url.database in (
        None,
        "",
        ":memory:",
    )


class DiffRunner:
    """Runs whole-run diffs in worker processes, or on the calling thread when processes
    are off (``AGENTFLIGHT_DIFF_PROCESSES=false``) or the database is in-memory SQLite,
    which another process can't open."""

    def __init__(self, engine: Engine, settings: Settings) -> None:
        self.engine = engine
        self.workers = settings.max_concurrent_diffs
        self.mode = "process" if settings.diff_processes and not _in_memory(engine) else "thread"
        self._url = engine.url.render_as_string(hide_password=False)
        self._pool: ProcessPoolExecutor | None = None
        self._lock = threading.Lock()

    def _executor(self) -> ProcessPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(
                    max_workers=self.workers, mp_context=multiprocessing.get_context("spawn")
                )
            return self._pool

    def run(
        self,
        session: Session,
        base_id: str,
        head_id: str,
        opts: diff.DiffOptions,
        abandoned_before_ns: int | None,
        *,
        as_json: bool,
    ) -> diff.RunDiff | bytes:
        if self.mode == "thread":
            result = service.diff_stored_runs(
                session, base_id, head_id, opts, abandoned_before_ns=abandoned_before_ns
            )
            return response_json(result) if as_json else result
        future = self._executor().submit(
            _job, self._url, base_id, head_id, opts, abandoned_before_ns, as_json
        )
        try:
            return future.result()
        except BrokenProcessPool as exc:
            with self._lock:  # start a fresh pool next time
                broken, self._pool = self._pool, None
            if broken is not None:
                broken.shutdown(wait=False, cancel_futures=True)
            raise DiffFailed(
                "the process running this diff exited before finishing (out of memory?)"
            ) from exc

    def close(self) -> None:
        with self._lock:
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)


def diff_by_id(
    session: Session,
    settings: Settings,
    gate: DiffGate,
    base_id: str,
    head_id: str,
    *,
    payload_diffs: bool = True,
    runner: DiffRunner | None = None,
    as_json: bool = False,
) -> Any:
    """A :class:`agentflight.diff.RunDiff`, or its JSON body with ``as_json``.

    Raises ``service.DiffRunNotFound`` (404), ``diff.DiffTooLarge`` (413),
    :class:`DiffBusy` (429) or :class:`DiffFailed` (503). Id checks run before taking a
    slot, so a bad id is never reported as busy."""
    for run_id in (base_id, head_id):
        if not service.valid_run_id(run_id):
            raise service.DiffRunNotFound("run not found")
    opts = options(settings, payload_diffs=payload_diffs)
    abandoned = settings.abandoned_before_ns(time.time_ns())
    with gate.slot():
        if runner is None:
            result = service.diff_stored_runs(
                session, base_id, head_id, opts, abandoned_before_ns=abandoned
            )
            return response_json(result) if as_json else result
        return runner.run(session, base_id, head_id, opts, abandoned, as_json=as_json)
