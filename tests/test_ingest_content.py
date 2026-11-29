"""Ingest refuses spans that can't be stored or read back: lone UTF-16 surrogates and
values nested deeper than jsonsafe.MAX_DEPTH. Only those spans are rejected (202 with
``rejected``/``error_message``); the rest of the batch is stored. Read and export paths
survive stored text that decodes to either (an escaped surrogate in a payload string,
legacy deep values)."""

from __future__ import annotations

import io
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select

from agentflight import attributes as A
from agentflight import bundle, jsonsafe, redaction
from agentflight.server import export
from agentflight.server.db import session_factory
from agentflight.server.models import Event, Run
from tests.conftest import TEST_KEY
from tests.test_export import export_bytes
from tests.test_import import P_RUN, importer_app, post, root_attrs, run_ids, source, store
from tests.test_status_and_limits import T, root, span

__all__ = ["source"]  # fixture used here


def counts(engine: Engine) -> tuple[int, int]:
    with engine.connect() as conn:
        runs = conn.execute(select(func.count()).select_from(Run)).scalar_one()
        events = conn.execute(select(func.count()).select_from(Event)).scalar_one()
    return runs, events


def raw_post(client: TestClient, body: str) -> Any:
    """POST /v1/spans with JSON text as written (``\\ud800`` escapes survive)."""
    return client.post(
        "/v1/spans", content=body.encode(), headers={"Content-Type": "application/json"}
    )


def nested(depth: int) -> Any:
    value: Any = "leaf"
    for _ in range(depth):
        value = [value]
    return value


@pytest.mark.parametrize(
    ("attrs", "where"),
    [
        (r'"attributes": {"agentflight.kind": "run", "x": "a\ud800b"}', "attribute 'x'"),
        (r'"attributes": {"agentflight.kind": "run", "x": {"y": ["\udfff"]}}', "attribute 'x'"),
        (r'"attributes": {"agentflight.kind": "run", "\ud800": 1}', "attribute '\\ud800'"),
        (
            r'"attributes": {"agentflight.kind": "run"}, '
            r'"events": [{"name": "e", "time_ns": 1, "attributes": {"k": "\ud800"}}]',
            "span event attribute 'k'",
        ),
    ],
)
def test_ingest_rejects_only_the_span_with_a_lone_surrogate(
    client: TestClient, attrs: str, where: str
) -> None:
    good = json.dumps(span(T, "1"))
    bad = (
        f'{{"trace_id": "{T}", "span_id": "{"0" * 16}", "name": "s", '
        f'"start_time_ns": 1, "end_time_ns": 2, {attrs}}}'
    )
    resp = raw_post(client, f'{{"spans": [{good}, {bad}]}}')
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["accepted"] == 1 and body["rejected"] == 1
    assert f"span 1 ({'0' * 16}): {where}" in body["error_message"]
    assert "lone UTF-16 surrogate" in body["error_message"]
    events = client.get(f"/v1/runs/{T}").json()["events"]
    assert [e["span_id"] for e in events] == [span(T, "1")["span_id"]]  # the good span


def test_ingest_rejects_only_the_span_nested_deeper_than_the_limit(
    client: TestClient, engine: Engine
) -> None:
    limit = jsonsafe.MAX_DEPTH
    deep = span(T, "2", attributes={"x": nested(limit + 1)})
    resp = client.post("/v1/spans", json={"spans": [root(), deep, span(T, "3")]})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["accepted"] == 2 and body["rejected"] == 1
    assert (
        f"span 1 ({deep['span_id']}): attribute 'x' is nested more than {limit}"
        in (body["error_message"])
    )
    stored = {e["span_id"] for e in client.get(f"/v1/runs/{T}").json()["events"]}
    assert deep["span_id"] not in stored and len(stored) == 2
    # exactly at the limit: stored, read back, exported and imported unchanged
    ok = root(attributes={"x": nested(limit)})
    assert client.post("/v1/spans", json={"spans": [ok]}).json()["rejected"] == 0
    assert client.get(f"/v1/runs/{T}").json()["events"][0]["attributes"]["x"] == nested(limit)


def test_mixed_batch_rejects_each_bad_span_and_stores_the_rest(client: TestClient) -> None:
    """A surrogate span and a too-deep span in one batch with valid spans: both bad ones
    are named in error_message, the valid ones are stored, nothing else is lost."""
    limit = jsonsafe.MAX_DEPTH
    sur = (
        f'{{"trace_id": "{T}", "span_id": "{"4" * 16}", "name": "s", '
        r'"start_time_ns": 1, "end_time_ns": 2, "attributes": {"x": "a\ud800"}}'
    )
    deep = json.dumps(span(T, "2", attributes={"y": nested(limit + 1)}))
    spans = [json.dumps(root()), sur, json.dumps(span(T, "1")), deep, json.dumps(span(T, "3"))]
    resp = raw_post(client, '{"spans": [' + ", ".join(spans) + "]}")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert (body["accepted"], body["rejected"]) == (3, 2)
    assert f"span 1 ({'4' * 16}): attribute 'x' holds a lone UTF-16" in body["error_message"]
    assert "span 3 (" in body["error_message"] and "nested more than" in body["error_message"]
    run = client.get(f"/v1/runs/{T}").json()
    assert run["event_count"] == 3


def test_depth_limit_round_trips_through_export_and_import(engine: Engine, source: Engine) -> None:
    value = nested(jsonsafe.MAX_DEPTH)
    store(source, P_RUN, ["one"], **{"x.deep": value})
    data = export_bytes(source, [P_RUN])
    assert len(list(bundle.read(io.BytesIO(data)))) == 5
    with importer_app(engine) as c:
        assert post(c, data).status_code == 200
    assert root_attrs(engine, P_RUN)["x.deep"] == value


def test_otlp_cannot_carry_a_lone_surrogate(engine: Engine) -> None:
    """Protobuf strings are UTF-8, and its JSON parser refuses an unpaired surrogate, so
    OTLP never delivers one: the body is a 400 and nothing is stored."""
    from tests.test_otlp import JS, _settings

    def otlp_span(sid: str, value: str) -> str:
        return (
            f'{{"traceId": "{T}", "spanId": "{sid * 16}", "name": "s{sid}", '
            '"startTimeUnixNano": "1", "endTimeUnixNano": "2", '
            f'"attributes": [{{"key": "x", "value": {{"stringValue": "{value}"}}}}]}}'
        )

    body = (
        '{"resourceSpans": [{"scopeSpans": [{"spans": ['
        + otlp_span("1", "fine")
        + ", "
        + otlp_span("2", r"\ud800")
        + "]}]}]}"
    )
    from agentflight.server import create_app

    headers = {"Authorization": f"Bearer {TEST_KEY}"}
    with TestClient(create_app(engine, _settings()), headers=headers) as api:
        resp = api.post("/v1/traces", content=body.encode(), headers=JS)
        assert resp.status_code == 400
        assert "Unpaired surrogate" in resp.json()["message"]
    assert counts(engine) == (0, 0)


def test_escaped_surrogate_in_a_payload_string_reads_exports_and_imports(
    client: TestClient, engine: Engine, source: Engine
) -> None:
    # Valid text (ASCII) whose JSON would decode to a lone surrogate: stored as it is.
    text = '{"q": "\\ud800"}'
    attrs = {A.KIND: A.TOOL, A.TOOL_NAME: "t", A.TOOL_ARGS: text, A.TOOL_RESULT: '"\\udfff"'}
    resp = client.post("/v1/spans", json={"spans": [root(), span(T, "1", attributes=attrs)]})
    assert resp.status_code == 202
    run = client.get(f"/v1/runs/{T}")  # was a 500 (UnicodeEncodeError rendering it)
    assert run.status_code == 200
    tool = next(e for e in run.json()["events"] if e["span_id"] == "1" * 16)
    assert tool["attributes"][A.TOOL_ARGS] == text  # kept as the stored string
    exported = client.get("/v1/export", params={"run_id": T})
    assert exported.status_code == 200
    with importer_app(source) as c:
        assert post(c, exported.content).status_code == 200
    assert run_ids(source) == {T}


def test_escaped_surrogate_in_run_metadata_is_kept_as_text(client: TestClient) -> None:
    meta = '{"team": "\\ud800"}'
    resp = client.post("/v1/spans", json={"spans": [root(attributes={A.RUN_METADATA: meta})]})
    assert resp.status_code == 202  # was a 500 (the run row couldn't be written)
    assert client.get(f"/v1/runs/{T}").json()["metadata"] == {"value": meta}


def test_legacy_deep_value_stops_export_with_a_message(engine: Engine) -> None:
    """A value stored before ingest checked depth: export says which run, not a crash."""
    store(engine, P_RUN, ["one"])
    with session_factory(engine)() as session:
        event = session.scalars(select(Event).where(Event.run_id == P_RUN)).first()
        assert event is not None
        event.attributes = {**event.attributes, "x.deep": nested(bundle.MAX_LINE_DEPTH)}
        session.commit()
    with pytest.raises(export.ExportError, match=f"run {P_RUN} can't be exported: .*nested"):
        export_bytes(engine, [P_RUN])


def test_redaction_handles_deep_and_surrogate_payload_text() -> None:
    policy = redaction.Policy.from_dict(
        {"rules": [{"name": "internal", "patterns": ["secret-[a-z]+"]}]}
    )

    def redact(value: str) -> str:
        result = redaction.redact_span_parts(policy, {"x": value}, [], None, max_chars=None)
        out = result.attributes["x"]
        assert isinstance(out, str)
        return out

    # JSON too deep to decode (json.loads would raise RecursionError): redacted as text
    deep = redact("[" * 5_000 + '"secret-abc"' + "]" * 5_000)
    assert "secret-abc" not in deep and deep.startswith("[" * 5_000)
    # decodes to a lone surrogate: the redacted JSON keeps it escaped, so it can be stored
    escaped = redact('{"a": "\\ud800", "b": "secret-abc"}')
    assert "secret-abc" not in escaped and "\\ud800" in escaped
    escaped.encode("utf-8")
