"""AGENTFLIGHT_PARENT_RUN: link a process's runs to a parent run named by its launcher."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from sqlalchemy import Engine

import agentflight
from agentflight import attributes as A
from agentflight.exporter import AgentFlightExporter
from agentflight.server import create_app
from agentflight.server.settings import Settings

ENV = "AGENTFLIGHT_PARENT_RUN"
PARENT, OTHER = "a" * 32, "c" * 32


def run_spans(memory_exporter: InMemorySpanExporter) -> dict[str, Any]:
    return {
        s.attributes[A.RUN_NAME]: s
        for s in memory_exporter.get_finished_spans()
        if s.attributes.get(A.KIND) == A.RUN
    }


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV, raising=False)


def test_env_parent_links_a_top_level_run(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, PARENT)
    with agentflight.run("child") as child:
        pass
    attrs = run_spans(memory_exporter)["child"].attributes
    assert attrs[A.RUN_PARENT_RUN_ID] == PARENT
    assert A.RUN_PARENT_SPAN_ID not in attrs  # the launcher's span isn't known
    assert A.RUN_PARENT_SOURCE not in attrs  # explicit, like parent_run_id=
    assert child.run_id != PARENT


def test_env_parent_is_read_when_the_run_starts(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    with agentflight.run("before"):
        pass
    monkeypatch.setenv(ENV, PARENT)
    with agentflight.run("after"):
        pass
    spans = run_spans(memory_exporter)
    assert A.RUN_PARENT_RUN_ID not in spans["before"].attributes
    assert spans["after"].attributes[A.RUN_PARENT_RUN_ID] == PARENT


def test_explicit_parent_run_id_wins_over_env(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, PARENT)
    with agentflight.run("child", parent_run_id=OTHER, parent_span_id="4" * 16):
        pass
    attrs = run_spans(memory_exporter)["child"].attributes
    assert attrs[A.RUN_PARENT_RUN_ID] == OTHER
    assert attrs[A.RUN_PARENT_SPAN_ID] == "4" * 16


def test_enclosing_run_wins_over_env(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In one process, a nested run links to the run around it; only top-level runs use env."""
    monkeypatch.setenv(ENV, PARENT)
    with agentflight.run("outer") as outer, agentflight.run("inner"):
        pass
    spans = run_spans(memory_exporter)
    assert spans["outer"].attributes[A.RUN_PARENT_RUN_ID] == PARENT
    assert spans["inner"].attributes[A.RUN_PARENT_RUN_ID] == outer.run_id


def test_an_explicit_bad_parent_does_not_fall_back_to_env(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV, PARENT)
    with agentflight.run("child", parent_run_id="nope"):
        pass
    assert A.RUN_PARENT_RUN_ID not in run_spans(memory_exporter)["child"].attributes


@pytest.mark.parametrize(
    "value",
    [
        "A" * 32,  # uppercase
        "a" * 31,
        "a" * 33,
        "a" * 32 + "\n",  # trailing newline: \Z, not $
        "\n" + "a" * 32,
        " " + "a" * 32,
        "g" * 32,
        "a" * 16,
        "parent",
        "0x" + "a" * 30,
    ],
)
def test_invalid_env_value_is_ignored_with_a_warning(
    memory_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    value: str,
) -> None:
    monkeypatch.setenv(ENV, value)
    with caplog.at_level(logging.WARNING, logger="agentflight"), agentflight.run("child") as child:
        pass
    attrs = run_spans(memory_exporter)["child"].attributes
    assert A.RUN_PARENT_RUN_ID not in attrs
    assert child.run_id  # recorded normally
    assert "AGENTFLIGHT_PARENT_RUN is not a 32-char lowercase hex run id (ignored)" in caplog.text
    assert value.strip() not in caplog.text  # the value itself isn't logged


def test_empty_env_value_is_silently_unset(
    memory_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A launcher clears the link for its children with AGENTFLIGHT_PARENT_RUN=''."""
    monkeypatch.setenv(ENV, "")
    with caplog.at_level(logging.WARNING, logger="agentflight"), agentflight.run("child"):
        pass
    assert A.RUN_PARENT_RUN_ID not in run_spans(memory_exporter)["child"].attributes
    assert caplog.text == ""


class _FixedTraceIds(RandomIdGenerator):
    """An OTel id generator whose runs all get ``trace_id``."""

    def __init__(self, trace_id: str) -> None:
        self.trace_id = int(trace_id, 16)

    def generate_trace_id(self) -> int:
        return self.trace_id


@pytest.mark.parametrize("via", ["env", "argument"])
def test_a_run_never_links_to_itself(
    memory_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    via: str,
) -> None:
    tracer = agentflight.get_recorder().tracer
    monkeypatch.setattr(tracer, "id_generator", _FixedTraceIds(PARENT))
    kwargs: dict[str, Any] = {}
    if via == "env":
        monkeypatch.setenv(ENV, PARENT)
    else:
        kwargs["parent_run_id"] = PARENT
    with (
        caplog.at_level(logging.WARNING, logger="agentflight"),
        agentflight.run("self", **kwargs) as run,
    ):
        pass
    assert run.run_id == PARENT
    attrs = run_spans(memory_exporter)["self"].attributes
    assert A.RUN_PARENT_RUN_ID not in attrs and A.RUN_PARENT_SPAN_ID not in attrs
    assert "a run can't be its own parent (parent link ignored)" in caplog.text


def test_env_reading_never_breaks_the_agent(
    memory_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("environment unavailable")

    monkeypatch.setattr(agentflight.sdk, "_env_parent", boom)
    with agentflight.run("child") as child:
        pass
    assert child.run_id
    assert A.RUN_PARENT_RUN_ID not in run_spans(memory_exporter)["child"].attributes


# SDK -> server, and across processes


@pytest.fixture
def api(engine: Engine) -> Iterator[TestClient]:
    c = TestClient(create_app(engine, Settings(auth_disabled=True)))
    agentflight.configure(exporter=AgentFlightExporter("http://testserver", client=c), batch=False)
    yield c
    agentflight.shutdown()


def test_env_parent_is_stored_as_explicit(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    with agentflight.run("launcher") as launcher:
        pass
    monkeypatch.setenv(ENV, launcher.run_id)
    with agentflight.run("spawned") as spawned:
        pass
    agentflight.flush()
    got = api.get(f"/v1/runs/{spawned.run_id}").json()
    assert got["parent_run_id"] == launcher.run_id
    assert got["parent_source"] == "explicit"
    assert got["parent_span_id"] is None
    kids = api.get("/v1/runs", params={"parent_run_id": launcher.run_id}).json()
    assert [r["id"] for r in kids["runs"]] == [spawned.run_id]


CHILD_SCRIPT = """
import json, os, subprocess, sys
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import agentflight
exporter = InMemorySpanExporter()
agentflight.configure(exporter=exporter, batch=False)
with agentflight.run(sys.argv[1]) as run:
    pass
agentflight.shutdown()
(span,) = exporter.get_finished_spans()
out = [{"run_id": run.run_id, "parent": span.attributes.get("agentflight.run.parent_run_id")}]
if len(sys.argv) > 2:  # spawn a grandchild, optionally overriding or clearing the variable
    env = dict(os.environ)
    if sys.argv[2] == "clear":
        env["AGENTFLIGHT_PARENT_RUN"] = ""
    elif sys.argv[2] == "override":
        env["AGENTFLIGHT_PARENT_RUN"] = run.run_id
    got = subprocess.run(
        [sys.executable, "-c", sys.argv[3], "grandchild"],
        env=env, check=True, capture_output=True, text=True,
    )
    out += json.loads(got.stdout)
print(json.dumps(out))
"""


@pytest.mark.parametrize(
    ("mode", "grandchild_parent"),
    [("inherit", "launcher"), ("override", "child"), ("clear", None)],
)
def test_descendant_processes_inherit_the_variable(
    mode: str, grandchild_parent: str | None
) -> None:
    env = {**os.environ, ENV: PARENT}
    got = subprocess.run(
        [sys.executable, "-c", CHILD_SCRIPT, "child", mode, CHILD_SCRIPT],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    child, grandchild = json.loads(got.stdout)
    assert child["parent"] == PARENT
    expected = {"launcher": PARENT, "child": child["run_id"], None: None}[grandchild_parent]
    assert grandchild["parent"] == expected
