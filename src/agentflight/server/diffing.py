"""Run diff for the API and the viewer: server limits and the concurrency gate."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session

from agentflight import diff
from agentflight.server import service
from agentflight.server.settings import Settings

RETRY_AFTER_SECONDS = 2


class DiffBusy(RuntimeError):
    """``AGENTFLIGHT_MAX_CONCURRENT_DIFFS`` diffs are already running (429)."""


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


def diff_by_id(
    session: Session,
    settings: Settings,
    gate: DiffGate,
    base_id: str,
    head_id: str,
    *,
    payload_diffs: bool = True,
) -> diff.RunDiff:
    """Raises ``service.DiffRunNotFound`` (404), ``diff.DiffTooLarge`` (413) or
    :class:`DiffBusy` (429). Id checks run before taking a slot, so a bad id is never
    reported as busy."""
    for run_id in (base_id, head_id):
        if not service.valid_run_id(run_id):
            raise service.DiffRunNotFound("run not found")
    with gate.slot():
        return service.diff_stored_runs(
            session,
            base_id,
            head_id,
            options(settings, payload_diffs=payload_diffs),
            abandoned_before_ns=settings.abandoned_before_ns(time.time_ns()),
        )
