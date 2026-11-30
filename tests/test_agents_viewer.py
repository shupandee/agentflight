"""Viewer pages of the agents view: /ui/runs/{id}/agents and /ui/runs/{id}?span=."""

from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from agentflight.server import create_app
from agentflight.server.settings import Settings
from tests.agent_runs import XSS, Builder, ten_agent_run

RUN = "c3" * 16
CHILD = "d4" * 16


@pytest.fixture
def ui(engine: Engine) -> TestClient:
    return TestClient(create_app(engine, Settings(auth_disabled=True)), follow_redirects=False)


def post(ui: TestClient, spans: list[dict[str, object]]) -> None:
    assert ui.post("/v1/spans", json={"spans": spans}).status_code == 202


def test_agents_tab_on_both_run_pages(ui: TestClient) -> None:
    b = Builder(RUN)
    b.run("r")
    post(ui, b.spans)
    run_page = ui.get(f"/ui/runs/{RUN}")
    assert f'href="/ui/runs/{RUN}/agents"' in run_page.text
    agents_page = ui.get(f"/ui/runs/{RUN}/agents")
    assert agents_page.status_code == 200
    assert 'class="active" aria-current="page">Agents' in agents_page.text
    assert "No sub-agents in this run." in agents_page.text
    # An empty view is not an error.
    assert 'role="alert"' not in agents_page.text and "st-error" not in agents_page.text


def test_ten_agent_page_answers_who_failed_and_who_cost_most(ui: TestClient) -> None:
    spans, ids = ten_agent_run(RUN, CHILD)
    post(ui, spans)
    page = ui.get(f"/ui/runs/{RUN}/agents")
    assert page.status_code == 200
    text = page.text
    assert "No sub-agents" not in text
    assert text.count('class="abox ') == 1 + 10 + 1 + 1  # main, agents, pending, child run
    summary = text.split('class="agents-summary"')[1].split("</section>")[0]
    assert "<strong>10</strong> agents" in summary
    assert "1</strong> failed" in summary and "test-runner" in summary
    assert "most tokens: <strong>implementer</strong>" in summary
    assert "1 running group" in summary and "1 linked run" in summary
    assert "new input" in text and "cache read" in text
    assert "separate run" in text and f'href="/ui/runs/{CHILD}"' in text
    assert "node not received yet" in text
    assert f"/ui/runs/{RUN}?span={ids['test-runner']}" in text
    # Escaped, never markup.
    assert XSS not in text
    assert "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt;" in text
    # No inline styles or scripts.
    assert "style=" not in text and "<script>" not in text.replace(
        '<script src="/ui/static/htmx-2.0.11.min.js" defer></script>', ""
    )


def test_show_all_nodes_toggle_and_sort_links(ui: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("graph")
    b.span(root, "node", "node:plan", attrs={"agentflight.node.name": "plan"})
    post(ui, b.spans)
    page = ui.get(f"/ui/runs/{RUN}/agents")
    assert "No sub-agents in this run." in page.text and "show all nodes" in page.text
    shown = ui.get(f"/ui/runs/{RUN}/agents", params={"all_nodes": "true", "sort": "tokens"})
    assert "graph node" in shown.text and "node:plan" in shown.text
    assert "No sub-agents" not in shown.text
    assert "agents only" in shown.text
    # An unknown sort falls back to start order rather than failing.
    assert ui.get(f"/ui/runs/{RUN}/agents", params={"sort": "cost"}).status_code == 200


def test_agent_subtree_page_shows_prompt_output_and_only_its_events(ui: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    other = b.agent(root, "other")
    b.tool(other, "OtherTool")
    agent = b.agent(
        root,
        "worker",
        task=f"fix {XSS}",
        model="m",
        prompt=json.dumps(f"PROMPT {XSS}"),
        output=json.dumps("FINAL REPORT"),
        status="error",
        message="it broke",
        extra={
            "agentflight.truncated": json.dumps(
                {"agentflight.node.output": {"original_length": 90000, "stored_length": 12}}
            )
        },
    )
    b.tool(agent, "MyTool")
    post(ui, b.spans)
    page = ui.get(f"/ui/runs/{RUN}", params={"span": agent})
    assert page.status_code == 200
    focus = page.text.split('class="focus"')[1].split("</section>")[0]
    assert "worker" in focus and "PROMPT" in focus and "FINAL REPORT" in focus
    assert "it broke" in focus
    assert "12 of 90,000 characters kept" in focus
    assert XSS not in page.text
    rows = page.text.split('id="events"')[1]
    assert "tool:MyTool" in rows and "tool:OtherTool" not in rows
    assert "2 events in this subtree" in focus


def test_subtree_paging_carries_the_span(ui: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    agent = b.agent(root, "busy")
    for _ in range(130):
        b.tool(agent, "Bash")
    b.tool(root, "outside")
    post(ui, b.spans)
    page = ui.get(f"/ui/runs/{RUN}", params={"span": agent})
    assert f"/ui/runs/{RUN}/events?offset=100&amp;span={agent}" in page.text
    assert "(100 of 131 shown)" in page.text
    more = ui.get(f"/ui/runs/{RUN}/events", params={"offset": 100, "span": agent})
    assert more.status_code == 200
    assert more.text.count("data-depth=") == 31 and "outside" not in more.text


def test_pending_group_page(ui: TestClient) -> None:
    b = Builder(RUN)
    b.run("r", ended=False)
    missing = b.new_id()
    b.tool(missing, "Grep")
    post(ui, b.spans)
    page = ui.get(f"/ui/runs/{RUN}", params={"span": missing})
    assert page.status_code == 200
    assert "node not received yet" in page.text and "tool:Grep" in page.text


def test_bad_or_unknown_spans_are_404(ui: TestClient) -> None:
    b = Builder(RUN)
    b.run("r")
    post(ui, b.spans)
    for span in ("nothex", "f" * 16, "<script>"):
        page = ui.get(f"/ui/runs/{RUN}", params={"span": span})
        assert page.status_code == 404, span
        assert "<script>" not in page.text.split("<main>")[1]
    assert ui.get(f"/ui/runs/{RUN}/events", params={"span": "bad"}).status_code == 404
    assert ui.get(f"/ui/runs/{'9' * 32}/agents").status_code == 404


def test_agents_page_has_the_security_headers(ui: TestClient) -> None:
    b = Builder(RUN)
    b.run("r")
    post(ui, b.spans)
    page = ui.get(f"/ui/runs/{RUN}/agents")
    assert re.search(
        r"script-src 'self'; style-src 'self'", page.headers["content-security-policy"]
    )
    assert page.headers["x-frame-options"] == "DENY"
