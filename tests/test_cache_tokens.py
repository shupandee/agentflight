"""Cached-read / cache-write token sub-counts: SDK normalisation, ingest, totals, bundles."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import Engine

import agentflight
from agentflight import attributes as A
from agentflight.integrations.openai import instrument_openai
from agentflight.server import importer, service
from agentflight.server.db import session_factory
from agentflight.server.models import Event, Run
from agentflight.usage import Usage, normalize_usage
from tests.agent_runs import Builder
from tests.test_export import export_bytes, make
from tests.test_import import do_import, hash_of, source, statuses  # noqa: F401
from tests.test_openai_integration import COMPLETION, FakeCompletions, fake_client

RUN = "e5" * 16

# -- normalisation of both provider conventions ---------------------------------------


def test_anthropic_input_excludes_cache_and_is_normalised_to_the_total() -> None:
    usage = {
        "input_tokens": 120,
        "cache_read_input_tokens": 36_000,
        "cache_creation_input_tokens": 1_500,
        "output_tokens": 800,
    }
    assert normalize_usage(usage) == Usage(
        tokens_in=37_620, tokens_out=800, cache_read_tokens=36_000, cache_write_tokens=1_500
    )
    # Object form (as the anthropic SDK returns), with no cache activity.
    obj = SimpleNamespace(
        input_tokens=50, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0
    )
    assert normalize_usage(obj) == Usage(50, 5, 0, 0)


def test_openai_prompt_tokens_include_cache_and_are_kept() -> None:
    usage = {
        "prompt_tokens": 2_000,
        "completion_tokens": 30,
        "prompt_tokens_details": {"cached_tokens": 1_792},
    }
    assert normalize_usage(usage) == Usage(2_000, 30, 1_792, None)
    assert normalize_usage({"prompt_tokens": 11, "completion_tokens": 7}) == Usage(11, 7)
    # OpenAI Responses API: input_tokens includes cache too.
    responses = {
        "input_tokens": 900,
        "output_tokens": 10,
        "input_tokens_details": {"cached_tokens": 512},
    }
    assert normalize_usage(responses) == Usage(900, 10, 512, None)


def test_langchain_usage_metadata_includes_cache() -> None:
    usage = {
        "input_tokens": 5_000,
        "output_tokens": 40,
        "input_token_details": {"cache_read": 4_000, "cache_creation": 600},
    }
    assert normalize_usage(usage) == Usage(5_000, 40, 4_000, 600)


@pytest.mark.parametrize("bad", [-1, 1.5, "12", True, None, [3]])
def test_only_non_negative_integers_are_counts(bad: Any) -> None:
    usage = normalize_usage({"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": bad}})
    assert usage.cache_read_tokens is None  # not reported, never 0
    assert normalize_usage({"input_tokens": 3, "cache_read_input_tokens": bad}).tokens_in == 3
    assert normalize_usage(object()) == Usage()
    assert normalize_usage(None) == Usage()


# -- SDK record() -----------------------------------------------------------------------


def _llm_attrs(exporter: InMemorySpanExporter) -> dict[str, Any]:
    (span,) = [s for s in exporter.get_finished_spans() if s.attributes.get(A.KIND) == A.LLM]
    return dict(span.attributes)


def test_record_keeps_total_input_by_default(memory_exporter: InMemorySpanExporter) -> None:
    with agentflight.run("r"), agentflight.llm_call("m", []) as call:
        call.record("ok", tokens_in=2_000, tokens_out=5, cache_read_tokens=1_500)
    attrs = _llm_attrs(memory_exporter)
    assert attrs[A.LLM_TOKENS_IN] == 2_000
    assert attrs[A.LLM_CACHE_READ_TOKENS] == 1_500
    assert A.LLM_CACHE_WRITE_TOKENS not in attrs  # not recorded, not 0


def test_record_normalises_input_that_excludes_cache(memory_exporter: InMemorySpanExporter) -> None:
    with agentflight.run("r"), agentflight.llm_call("m", []) as call:
        call.record(
            "ok",
            tokens_in=120,
            cache_read_tokens=36_000,
            cache_write_tokens=1_500,
            input_includes_cache=False,
        )
    attrs = _llm_attrs(memory_exporter)
    assert attrs[A.LLM_TOKENS_IN] == 37_620
    assert (attrs[A.LLM_CACHE_READ_TOKENS], attrs[A.LLM_CACHE_WRITE_TOKENS]) == (36_000, 1_500)
    assert call.tokens_in == 37_620


def test_record_reads_a_provider_usage_object(memory_exporter: InMemorySpanExporter) -> None:
    usage = {"input_tokens": 10, "output_tokens": 2, "cache_read_input_tokens": 90}
    with agentflight.run("r"), agentflight.llm_call("m", []) as call:
        call.record("ok", usage=usage)
    attrs = _llm_attrs(memory_exporter)
    assert (attrs[A.LLM_TOKENS_IN], attrs[A.LLM_TOKENS_OUT]) == (100, 2)
    assert attrs[A.LLM_CACHE_READ_TOKENS] == 90


def test_record_ignores_bad_cache_counts(
    memory_exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    with agentflight.run("r"), agentflight.llm_call("m", []) as call:
        call.record("ok", tokens_in=10, cache_read_tokens=-5, cache_write_tokens=2.5)  # type: ignore[arg-type]
    attrs = _llm_attrs(memory_exporter)
    assert attrs[A.LLM_TOKENS_IN] == 10
    assert A.LLM_CACHE_READ_TOKENS not in attrs and A.LLM_CACHE_WRITE_TOKENS not in attrs
    assert "must be a non-negative integer" in caplog.text


def test_openai_integration_records_cached_tokens(memory_exporter: InMemorySpanExporter) -> None:
    response = json.loads(json.dumps(COMPLETION))
    response["usage"] = {
        "prompt_tokens": 1_200,
        "completion_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 1_024},
    }
    client = instrument_openai(fake_client(FakeCompletions(response)))
    with agentflight.run("r"):
        client.chat.completions.create(model="gpt-test", messages=[])
    attrs = _llm_attrs(memory_exporter)
    assert attrs[A.LLM_TOKENS_IN] == 1_200 and attrs[A.LLM_CACHE_READ_TOKENS] == 1_024
    assert A.LLM_CACHE_WRITE_TOKENS not in attrs


# -- server: ingest, columns, totals ----------------------------------------------------


def _columns(engine: Engine, span_id: str) -> tuple[Any, Any]:
    with session_factory(engine)() as session:
        event = session.get(Event, (span_id, RUN))
        assert event is not None
        return event.tokens_cache_read, event.tokens_cache_write


def test_ingest_copies_only_non_negative_integers(engine: Engine) -> None:
    client = make(engine)
    b = Builder(RUN)
    root = b.run("r")
    good = b.llm(root, 100, 1, cache_read=80, cache_write=0)
    cases = {}
    for bad in (-1, 1.5, "12", True, None):
        span_id = b.llm(root, 10, 1)
        b.spans[-1]["attributes"][A.LLM_CACHE_READ_TOKENS] = bad
        cases[span_id] = bad
    tool = b.tool(root, "t")
    b.spans[-1]["attributes"][A.LLM_CACHE_READ_TOKENS] = 5  # only llm events count
    assert client.post("/v1/spans", json={"spans": b.spans}).status_code == 202
    assert _columns(engine, good) == (80, 0)
    for span_id in cases:
        assert _columns(engine, span_id) == (None, None)
    assert _columns(engine, tool) == (None, None)
    run = client.get(f"/v1/runs/{RUN}").json()
    assert run["tokens_in"] == 150
    assert (run["tokens_cache_read"], run["tokens_cache_write"]) == (80, 0)
    # The attribute itself is stored as sent (only the column ignores it).
    event = client.get(f"/v1/runs/{RUN}/events/{next(iter(cases))}").json()
    assert event["attributes"][A.LLM_CACHE_READ_TOKENS] == -1


def test_run_totals_are_null_when_nothing_reported(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    b.llm(root, 10, 1)
    assert client.post("/v1/spans", json={"spans": b.spans}).status_code == 202
    run = client.get(f"/v1/runs/{RUN}").json()
    assert run["tokens_cache_read"] is None and run["tokens_cache_write"] is None
    listed = client.get("/v1/runs").json()["runs"][0]
    assert listed["tokens_cache_read"] is None


def test_run_page_shows_new_input(engine: Engine) -> None:
    from agentflight.server import create_app
    from agentflight.server.settings import Settings

    ui = TestClient(create_app(engine, Settings(auth_disabled=True)))
    b = Builder(RUN)
    root = b.run("r")
    b.llm(root, 37_620, 800, cache_read=36_000, cache_write=1_500)
    assert ui.post("/v1/spans", json={"spans": b.spans}).status_code == 202
    page = ui.get(f"/ui/runs/{RUN}").text
    assert "new input 120" in page and "cache read 36,000" in page


def test_cache_keys_are_protected_from_server_redaction() -> None:
    from agentflight import redaction

    assert redaction.is_protected(A.LLM_CACHE_READ_TOKENS)
    assert redaction.is_protected(A.LLM_CACHE_WRITE_TOKENS)


# -- bundles: schema_version 1 unchanged, columns recomputed on import -------------------


def test_export_import_keeps_attributes_and_recomputes_columns(
    engine: Engine,
    source: Engine,  # noqa: F811
) -> None:
    b = Builder(RUN)
    root = b.run("r")
    llm = b.llm(root, 37_620, 800, cache_read=36_000, cache_write=1_500)
    b.llm(root, 10, 1)
    with session_factory(source)() as session:
        service.ingest_spans(session, [service.SpanIn(**s) for s in b.spans])
    data = export_bytes(source, [RUN])
    header = json.loads(data.splitlines()[0])
    assert header["schema_version"] == 1
    assert b"tokens_cache_read" not in data  # derived columns aren't in the bundle
    assert b'"agentflight.llm.cache_read_tokens":36000' in data.replace(b" ", b"")
    assert statuses(do_import(engine, data)) == {RUN: importer.IMPORTED}
    assert hash_of(engine, RUN) == hash_of(source, RUN)
    with session_factory(engine)() as session:
        event = session.get(Event, (llm, RUN))
        run = session.get(Run, RUN)
        assert event is not None and run is not None
        assert (event.tokens_cache_read, event.tokens_cache_write) == (36_000, 1_500)
        assert (run.tokens_cache_read, run.tokens_cache_write) == (36_000, 1_500)
        assert run.tokens_in == 37_630
