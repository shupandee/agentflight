"""agentflight.agent(): agent node spans for the agents view."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

import agentflight
from agentflight import attributes as A


def nodes(exporter: InMemorySpanExporter) -> dict[str, object]:
    return {
        s.attributes[A.AGENT_NAME]: s
        for s in exporter.get_finished_spans()
        if A.AGENT_NAME in (s.attributes or {})
    }


def test_agent_sets_marker_task_model_input_output(memory_exporter: InMemorySpanExporter) -> None:
    with (
        agentflight.run("lead"),
        agentflight.agent(
            "researcher", task="Find flaky tests", model="m-1", input={"prompt": "go"}
        ) as a,
    ):
        assert a.input == {"prompt": "go"}
        a.output = "report: 3 flaky tests"
    span = nodes(memory_exporter)["researcher"]
    attrs = span.attributes  # type: ignore[attr-defined]
    assert attrs[A.KIND] == A.NODE
    assert attrs[A.AGENT_NAME] == "researcher" and attrs[A.NODE_NAME] == "researcher"
    assert attrs[A.AGENT_TASK] == "Find flaky tests" and attrs[A.AGENT_MODEL] == "m-1"
    assert json.loads(attrs[A.NODE_INPUT]) == {"prompt": "go"}
    assert json.loads(attrs[A.NODE_OUTPUT]) == "report: 3 flaky tests"
    assert A.AGENT_LAUNCH_SPAN_ID not in attrs
    assert span.status.status_code == StatusCode.OK  # type: ignore[attr-defined]
    assert span.name == "agent:researcher"  # type: ignore[attr-defined]


def test_agent_name_only(memory_exporter: InMemorySpanExporter) -> None:
    with agentflight.run("lead"), agentflight.agent("docs-writer"):
        pass
    attrs = nodes(memory_exporter)["docs-writer"].attributes  # type: ignore[attr-defined]
    assert A.AGENT_TASK not in attrs and A.AGENT_MODEL not in attrs and A.NODE_INPUT not in attrs


def test_agents_nest_and_link_launchers(memory_exporter: InMemorySpanExporter) -> None:
    @agentflight.tool
    def delegate() -> str:
        with agentflight.agent("worker"):
            pass
        return "done"

    with agentflight.run("lead"), agentflight.agent("lead") as lead:
        delegate()
        launcher = lead.span_id
        assert launcher is not None and len(launcher) == 16
        with agentflight.agent("reviewer", launch_span_id=launcher):
            pass
    spans = nodes(memory_exporter)
    tool = next(s for s in memory_exporter.get_finished_spans() if s.attributes[A.KIND] == A.TOOL)
    assert spans["worker"].parent.span_id == tool.context.span_id  # type: ignore[attr-defined]
    assert tool.parent.span_id == spans["lead"].context.span_id  # type: ignore[attr-defined,union-attr]
    attrs = spans["reviewer"].attributes  # type: ignore[attr-defined]
    assert attrs[A.AGENT_LAUNCH_SPAN_ID] == launcher


def test_bad_launch_span_id_is_ignored(
    memory_exporter: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    with agentflight.run("r"), agentflight.agent("x", launch_span_id="nope"):
        pass
    assert A.AGENT_LAUNCH_SPAN_ID not in nodes(memory_exporter)["x"].attributes  # type: ignore[attr-defined]
    assert "launch_span_id" in caplog.text


def test_agent_error_propagates_and_marks_the_span(memory_exporter: InMemorySpanExporter) -> None:
    with pytest.raises(ValueError), agentflight.run("r"), agentflight.agent("bad"):
        raise ValueError("boom")
    span = nodes(memory_exporter)["bad"]
    assert span.status.status_code == StatusCode.ERROR  # type: ignore[attr-defined]


def test_agent_outside_a_run_never_raises() -> None:
    agentflight.configure(exporter=InMemorySpanExporter(), batch=False)
    try:
        with agentflight.agent("solo", task="t") as a:
            a.output = "ok"
    finally:
        agentflight.shutdown()


def test_agent_payloads_are_truncated_like_other_payloads() -> None:
    exporter = InMemorySpanExporter()
    agentflight.configure(exporter=exporter, batch=False, max_attr_chars=50)
    try:
        with agentflight.run("r"), agentflight.agent("big") as a:
            a.output = "x" * 500
    finally:
        agentflight.shutdown()
    attrs = nodes(exporter)["big"].attributes  # type: ignore[attr-defined]
    assert A.NODE_OUTPUT in json.loads(attrs[A.TRUNCATED])


def test_recorded_agents_reach_the_agents_view(recorded: TestClient) -> None:
    with agentflight.run("lead") as run, agentflight.agent("lead", task="t") as lead:
        with agentflight.llm_call("m", []) as call:
            call.record("ok", tokens_in=1_000, cache_read_tokens=900)

        @agentflight.tool
        def spawn() -> None:
            with (
                agentflight.agent("worker", task="w", model="m-2"),
                agentflight.llm_call("m-2", []) as c,
            ):
                c.record("ok", tokens_in=50, tokens_out=5)

        spawn()
        lead.output = "done"
    agentflight.flush()
    view = recorded.get(f"/v1/runs/{run.run_id}/agents").json()
    boxes = {b["name"]: b for b in view["agents"] if b["type"] == "agent"}
    assert view["agent_count"] == 2
    assert boxes["worker"]["parent"] == boxes["lead"]["id"]
    assert boxes["lead"]["tokens_in"] == 1_050 and boxes["lead"]["tokens_cache_read"] == 900
    assert boxes["lead"]["tokens_new_input"] == 150
    assert boxes["worker"]["model"] == "m-2" and boxes["worker"]["tokens_cache_read"] is None
