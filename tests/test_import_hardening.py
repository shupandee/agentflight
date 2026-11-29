"""Import hardening: reader input that used to crash (lone surrogates, deep nesting) is a
BundleError, and POST /v1/import spools the body before it takes the import lock."""

from __future__ import annotations

import asyncio
import io
import json
import threading
from typing import Any

import pytest
from sqlalchemy import Engine
from starlette.requests import ClientDisconnect

from agentflight import bundle, jsonsafe
from agentflight.server import create_app, export
from agentflight.server.settings import Settings
from tests.conftest import TEST_KEY
from tests.test_export import export_bytes
from tests.test_import import (
    KEYS,
    P_RUN,
    X_RUN,
    importer_app,
    post,
    run_ids,
    source,
    store,
    upload_spill,
)

__all__ = ["source", "upload_spill"]  # fixtures used here

RESULT = b'"agentflight.tool.result":"one"'


def poisoned(source: Engine, value: bytes) -> bytes:
    """A real one-run bundle with ``value`` (raw JSON text) added as an attribute."""
    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    assert data.count(RESULT) == 1
    return data.replace(RESULT, RESULT + b',"x.extra":' + value)


def one_line_bundle(source: Engine, line: bytes) -> bytes:
    """A real bundle with its first event line replaced by ``line``."""
    store(source, P_RUN, ["one"])
    out = export_bytes(source, [P_RUN]).splitlines(keepends=True)
    out[2] = line + b"\n"
    return b"".join(out)


def nested_text(depth: int) -> bytes:
    return b"[" * depth + b"1" + b"]" * depth


CASES = {
    # 1a: \ud800 decoded to a str that can't be UTF-8 encoded (UnicodeEncodeError)
    "lone-surrogate": (lambda s: poisoned(s, rb'"\ud800"'), "lone UTF-16 surrogate"),
    "lone-surrogate-key": (
        lambda s: poisoned(s, rb'{"\udfff": 1}'),
        "lone UTF-16 surrogate",
    ),
    # 1b: ~1,500 levels: RecursionError from bundle.normalize (or json.loads)
    "nested-1500": (
        lambda s: poisoned(s, nested_text(1_500)),
        "nested 1503 levels deep; the limit is 128",
    ),
    # 1c: a line of 200,000 "[": RecursionError from json.loads
    "brackets-200000": (
        lambda s: one_line_bundle(s, b"[" * 200_000),
        "line 3 is nested 200000 levels deep; the limit is 128",
    ),
}


@pytest.mark.parametrize("case", list(CASES))
def test_reader_refuses_crash_inputs_with_bundle_error(source: Engine, case: str) -> None:
    build, message = CASES[case]
    data = build(source)
    with pytest.raises(bundle.BundleError, match=message) as info:
        list(bundle.read(io.BytesIO(data)))
    assert not isinstance(info.value, bundle.BundleTooLarge)


@pytest.mark.parametrize("case", list(CASES))
def test_import_api_refuses_crash_inputs_with_400(
    engine: Engine, source: Engine, case: str
) -> None:
    build, message = CASES[case]
    data = build(source)
    with importer_app(engine) as c:
        for params in ({}, {"dry_run": "true"}, {"atomic": "true"}):
            resp = post(c, data, **params)
            assert resp.status_code == 400, resp.text
            detail = resp.json()["detail"]
            assert detail.startswith("import refused, nothing written: ")
            assert message in detail
    assert run_ids(engine) == set()


def test_reader_depth_limit_boundary(source: Engine) -> None:
    # line -> event -> attributes -> value: 3 envelope levels around the value
    ok = poisoned(source, nested_text(bundle.MAX_LINE_DEPTH - 3))
    with pytest.raises(bundle.BundleError, match="content_sha256") as info:
        list(bundle.read(io.BytesIO(ok)))  # parsed fine; only the hash (now wrong) fails
    assert "deep" not in str(info.value)
    source_deeper = poisoned(source, nested_text(bundle.MAX_LINE_DEPTH - 2))
    with pytest.raises(bundle.BundleError, match="nested 129 levels deep"):
        list(bundle.read(io.BytesIO(source_deeper)))


def test_brackets_inside_strings_do_not_count(engine: Engine, source: Engine) -> None:
    """A real, valid bundle whose attribute *text* holds 200,000 brackets imports."""
    store(source, P_RUN, ["one"], **{"x.text": "[" * 200_000 + "{" * 10})
    data = export_bytes(source, [P_RUN])
    assert len(list(bundle.read(io.BytesIO(data)))) == 5  # header, run, 2 events, end
    with importer_app(engine) as c:
        assert post(c, data).status_code == 200
    assert run_ids(engine) == {P_RUN}


def test_normalize_and_canonical_raise_bundle_error() -> None:
    deep: Any = 1
    for _ in range(1_500):
        deep = [deep]
    with pytest.raises(bundle.BundleError, match="nested more than 128"):
        bundle.normalize(deep)
    with pytest.raises(bundle.BundleError, match="lone UTF-16 surrogate"):
        bundle.canonical({"a": "\ud800"})


# --- POST /v1/import: spool first, then the lock ---------------------------------------------


class SpyLock:
    """The app's import lock, recording when it is taken."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.acquired = 0

    def acquire(self, blocking: bool = True) -> bool:
        got = self.lock.acquire(blocking=blocking)
        self.acquired += got
        return got

    def release(self) -> None:
        self.lock.release()

    def locked(self) -> bool:
        return self.lock.locked()


def _scope(params: str = "") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/import",
        "raw_path": b"/v1/import",
        "root_path": "",
        "query_string": params.encode(),
        "headers": [  # no Content-Length: a chunked upload
            (b"authorization", f"Bearer {TEST_KEY}".encode()),
            (b"content-type", bundle.MEDIA_TYPE.encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
    }


async def _call(app: Any, receive: Any, params: str = "") -> tuple[int, bytes]:
    status, body = 0, b""

    async def send(message: dict[str, Any]) -> None:
        nonlocal status, body
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            body += message.get("body", b"")

    await app(_scope(params), receive, send)
    return status, body


def _body(data: bytes) -> Any:
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            await asyncio.Event().wait()  # disconnect never comes while handling
        sent = True
        return {"type": "http.request", "body": data, "more_body": False}

    return receive


def test_slow_upload_does_not_block_another_import(
    engine: Engine, source: Engine, upload_spill: list[Any]
) -> None:
    store(source, P_RUN, ["one"])
    store(source, X_RUN, ["two"])
    slow_data = export_bytes(source, [P_RUN])
    fast_data = export_bytes(source, [X_RUN])
    app = create_app(engine, Settings(api_key=TEST_KEY, scoped_keys=KEYS))
    spy = SpyLock()
    app.state.import_lock = spy

    async def scenario() -> None:
        first_chunk_read, finish_upload = asyncio.Event(), asyncio.Event()
        parts = [slow_data[:100], slow_data[100:]]

        async def slow_receive() -> dict[str, Any]:
            if not parts:
                await asyncio.Event().wait()
            if len(parts) == 1:
                await finish_upload.wait()  # the client stalls mid-upload
            chunk = parts.pop(0)
            if parts:
                first_chunk_read.set()
            return {"type": "http.request", "body": chunk, "more_body": bool(parts)}

        slow = asyncio.create_task(_call(app, slow_receive))
        await asyncio.wait_for(first_chunk_read.wait(), 10)
        assert spy.acquired == 0 and not spy.locked()  # mid-upload, lock not held
        status, body = await asyncio.wait_for(_call(app, _body(fast_data)), 30)
        assert status == 200, body  # not 429: the stalled upload holds no lock
        assert json.loads(body)["runs"][0]["run_id"] == X_RUN
        assert spy.acquired == 1
        finish_upload.set()
        status, body = await asyncio.wait_for(slow, 30)
        assert status == 200, body
        assert spy.acquired == 2 and not spy.locked()

    asyncio.run(scenario())
    assert run_ids(engine) == {P_RUN, X_RUN}
    assert len(upload_spill) == 2 and all(fh.closed for fh in upload_spill)


def test_lock_is_taken_after_the_body_is_spooled(
    engine: Engine, source: Engine, upload_spill: list[Any]
) -> None:
    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    with importer_app(engine) as c:
        seen: list[tuple[bool, int]] = []

        class Recording(SpyLock):
            def acquire(self, blocking: bool = True) -> bool:
                fh = upload_spill[-1]
                seen.append((fh.closed, fh.tell()))
                return super().acquire(blocking)

        lock = Recording()
        c.app.state.import_lock = lock  # type: ignore[attr-defined]
        assert post(c, data).status_code == 200
        assert seen == [(False, len(data))]  # the whole body was on disk first
        # while another import holds the lock: 429 once spooled, and the file is closed
        assert lock.lock.acquire(blocking=False)
        try:
            busy = post(c, data)
        finally:
            lock.lock.release()
        assert busy.status_code == 429 and busy.headers["Retry-After"] == "5"
        assert seen[-1] == (False, len(data))
    assert len(upload_spill) == 2 and all(fh.closed for fh in upload_spill)


def test_aborted_upload_closes_spill_file_without_taking_the_lock(
    engine: Engine, source: Engine, upload_spill: list[Any]
) -> None:
    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    app = create_app(engine, Settings(api_key=TEST_KEY, scoped_keys=KEYS))
    spy = SpyLock()
    app.state.import_lock = spy
    messages = [
        {"type": "http.request", "body": data[:50], "more_body": True},
        {"type": "http.disconnect"},  # the client went away mid-upload
    ]

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    with pytest.raises(ClientDisconnect):  # a server logs it; nobody is left to answer
        asyncio.run(_call(app, receive))
    assert spy.acquired == 0
    assert len(upload_spill) == 1 and upload_spill[0].closed
    assert run_ids(engine) == set()


def test_over_cap_upload_closes_spill_file_without_taking_the_lock(
    engine: Engine, source: Engine, upload_spill: list[Any]
) -> None:
    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    app = create_app(
        engine, Settings(api_key=TEST_KEY, scoped_keys=KEYS, max_body_bytes=len(data) - 1)
    )
    spy = SpyLock()
    app.state.import_lock = spy
    chunks = [data[:100], data[100:]]

    async def receive() -> dict[str, Any]:
        if not chunks:
            return {"type": "http.disconnect"}
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    status, body = asyncio.run(_call(app, receive))  # chunked: no Content-Length to check
    assert status == 413, body
    assert spy.acquired == 0
    assert len(upload_spill) == 1 and upload_spill[0].closed
    assert run_ids(engine) == set()


def test_spill_writes_run_off_the_event_loop(
    engine: Engine, source: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentflight.server import app as app_module

    store(source, P_RUN, ["one"])
    data = export_bytes(source, [P_RUN])
    monkeypatch.setattr(app_module, "SPOOL_WRITE_BATCH", 64)
    loop_threads: set[int] = set()
    write_threads: list[int] = []
    real = export.spill_file

    class Watched:
        def __init__(self, fh: Any) -> None:
            self.fh = fh

        def write(self, chunk: bytes) -> int:
            write_threads.append(threading.get_ident())
            return int(self.fh.write(chunk))

        def __getattr__(self, name: str) -> Any:
            return getattr(self.fh, name)

    monkeypatch.setattr(export, "spill_file", lambda: Watched(real()))
    app = create_app(engine, Settings(api_key=TEST_KEY, scoped_keys=KEYS))
    chunks = [data[i : i + 40] for i in range(0, len(data), 40)]

    async def receive() -> dict[str, Any]:
        loop_threads.add(threading.get_ident())
        if not chunks:
            await asyncio.Event().wait()
        chunk = chunks.pop(0)
        return {"type": "http.request", "body": chunk, "more_body": bool(chunks)}

    status, body = asyncio.run(_call(app, receive))
    assert status == 200, body
    assert len(loop_threads) == 1
    assert write_threads and loop_threads.isdisjoint(write_threads)
    assert len(write_threads) < len(data) // 40  # batched, not one write per chunk


def test_jsonsafe_limit_fits_in_a_bundle_line() -> None:
    assert jsonsafe.MAX_DEPTH + 5 <= bundle.MAX_LINE_DEPTH
