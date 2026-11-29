"""Import hardening: reader input that used to crash (lone surrogates, deep nesting) is a
BundleError."""

from __future__ import annotations

import io
from typing import Any

import pytest
from sqlalchemy import Engine

from agentflight import bundle, jsonsafe
from tests.test_export import export_bytes
from tests.test_import import (
    P_RUN,
    importer_app,
    post,
    run_ids,
    source,
    store,
)

__all__ = ["source"]  # fixture used here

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


def test_jsonsafe_limit_fits_in_a_bundle_line() -> None:
    assert jsonsafe.MAX_DEPTH + 5 <= bundle.MAX_LINE_DEPTH
