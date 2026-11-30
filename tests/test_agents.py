"""The agents view: GET /v1/runs/{id}/agents and its roll-ups (agentflight.server.agents)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

from agentflight import attributes as A
from agentflight import redaction
from agentflight.server import create_app
from agentflight.server.agents import new_input
from agentflight.server.settings import Settings, parse_api_keys
from tests.agent_runs import XSS, Builder, ten_agent_run
from tests.conftest import TEST_KEY

RUN = "a1" * 16
CHILD = "b2" * 16


def post(client: TestClient, spans: list[dict[str, Any]]) -> None:
    response = client.post("/v1/spans", json={"spans": spans})
    assert response.status_code == 202, response.text
    assert response.json()["accepted"] == len(spans)


def agents(client: TestClient, run_id: str = RUN, **params: Any) -> dict[str, Any]:
    response = client.get(f"/v1/runs/{run_id}/agents", params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def by_name(view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {b["name"] if b["type"] != "root" else "main": b for b in view["agents"]}


def assert_main_matches_run(client: TestClient, view: dict[str, Any], run_id: str = RUN) -> None:
    run = client.get(f"/v1/runs/{run_id}", params={"events_limit": 1}).json()
    main = view["agents"][0]
    assert main["id"] == "main" and main["type"] == "root"
    for key in ("tokens_in", "tokens_out", "llm_calls", "tool_calls", "errors", "error_events"):
        assert main[key] == run[key], key
    assert main["tokens_cache_read"] == run["tokens_cache_read"]
    assert main["tokens_cache_write"] == run["tokens_cache_write"]
    assert main["span_count"] == run["event_count"]


# -- unit ----------------------------------------------------------------------------


def test_new_input_is_total_minus_cache_and_never_negative() -> None:
    assert new_input(1000, None, None) == (None, False)
    assert new_input(1000, 900, None) == (100, False)
    assert new_input(1000, 600, 300) == (100, False)
    assert new_input(1000, 0, 0) == (1000, False)
    # A malformed sender: sub-counts larger than the total. Clamped and flagged.
    assert new_input(100, 90, 20) == (0, True)


# -- what counts as an agent ---------------------------------------------------------


def test_run_without_agents_is_200_with_agent_count_zero(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("plain")
    step = b.span(root, "node", "node:plan", attrs={A.NODE_NAME: "plan"})
    b.llm(step, 100, 10)
    post(client, b.spans)
    view = agents(client)
    assert view["agent_count"] == 0 and view["pending_count"] == 0
    assert [box["id"] for box in view["agents"]] == ["main"]
    assert_main_matches_run(client, view)
    # Plain graph nodes only behind the toggle, and not counted as agents.
    shown = agents(client, all_nodes=True)
    assert shown["agent_count"] == 0 and shown["node_count"] == 1
    assert shown["agents"][1]["type"] == "node" and shown["agents"][1]["name"] == "node:plan"


def test_agent_needs_only_the_name_marker(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    a = b.agent(root, "docs-writer")  # no task, no model
    b.llm(a, 10, 1, model="m-1")
    b.span(root, "node", "node:x", attrs={A.AGENT_TASK: "task without name"})
    post(client, b.spans)
    boxes = by_name(agents(client))
    assert set(boxes) == {"main", "docs-writer"}
    box = boxes["docs-writer"]
    assert box["task"] is None
    assert box["model"] == "m-1" and box["model_inferred"] is True


def test_redacted_or_dropped_name_still_counts() -> None:
    # None of agentflight.agent.* are protected from server redaction.
    for key in (A.AGENT_NAME, A.AGENT_TASK, A.AGENT_MODEL, A.AGENT_LAUNCH_SPAN_ID):
        assert not redaction.is_protected(key)
    assert redaction.is_protected(A.LLM_CACHE_READ_TOKENS)
    assert redaction.is_protected(A.LLM_CACHE_WRITE_TOKENS)


@pytest.mark.parametrize("action", ["mask", "drop"])
def test_agent_name_redacted_by_the_server_policy(
    engine: Engine, tmp_path: Any, action: str
) -> None:
    policy = tmp_path / "redaction.toml"
    policy.write_text(
        'version = 1\n\n[[rules]]\nname = "agent-names"\n'
        f'action = "{action}"\n'
        'attributes = ["agentflight.agent.name", "agentflight.agent.task"]\n\n'
        '[[rules]]\nname = "prompts"\nattributes = ["agentflight.node.input"]\n'
    )
    settings = Settings(auth_disabled=True, redaction_file=str(policy))
    client = TestClient(create_app(engine, settings))
    with client:
        b = Builder(RUN)
        root = b.run("r")
        a = b.agent(root, "secret-agent", task="secret task", prompt="secret prompt")
        b.llm(a, 5, 1)
        post(client, b.spans)
        view = agents(client)
        assert view["agent_count"] == 1
        box = view["agents"][1]
        assert box["redacted"] == ["name", "task"]
        # Span names (and the protected agentflight.node.name) are structural and never
        # redacted; the agent.* values are.
        assert "secret task" not in str(view)
        if action == "drop":
            assert box["name"] is None and box["task"] is None
        page = client.get(f"/ui/runs/{RUN}?span={a}")
        assert page.status_code == 200
        assert "secret task" not in page.text and "secret prompt" not in page.text
        assert "redacted by the server (prompts)" in page.text
        listing = client.get(f"/ui/runs/{RUN}/agents")
        assert "name redacted" in listing.text and "secret task" not in listing.text


# -- hierarchy -----------------------------------------------------------------------


def test_nested_shape_parent_is_nearest_agent_ancestor(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    lead = b.agent(b.tool(root, "Task"), "lead")
    launch = b.tool(lead, "Task")
    worker = b.agent(launch, "worker")
    b.llm(worker, 100, 10)
    b.llm(lead, 50, 5)
    post(client, b.spans)
    view = agents(client)
    boxes = by_name(view)
    assert boxes["lead"]["parent"] == "main"
    assert boxes["worker"]["parent"] == lead
    assert boxes["worker"]["depth"] == 2
    # Inclusive roll-ups: the lead includes its worker.
    assert boxes["lead"]["tokens_in"] == 150 and boxes["lead"]["sub_agents"] == 1
    assert boxes["worker"]["tokens_in"] == 100
    assert_main_matches_run(client, view)


@pytest.mark.parametrize("tool", ["Task", "Agent", "spawn_subagent"])
def test_hook_shape_parent_comes_from_launch_span(client: TestClient, tool: str) -> None:
    """Every agent node under the root, linked to its launcher by launch_span_id. The
    launching tool's name doesn't matter (Claude Code: "Agent", older: "Task")."""
    b = Builder(RUN)
    root = b.run("r")
    t1 = b.tool(root, tool)
    lead = b.agent(root, "lead", launch=t1)
    t2 = b.tool(lead, tool)
    worker = b.agent(root, "worker", launch=t2)
    t3 = b.tool(worker, tool)
    grand = b.agent(root, "grandchild", launch=t3)
    b.llm(grand, 7, 1)
    post(client, b.spans)
    boxes = by_name(agents(client))
    assert boxes["lead"]["parent"] == "main"
    assert boxes["worker"]["parent"] == lead
    assert boxes["grandchild"]["parent"] == worker
    assert boxes["lead"]["launched_from"] == {"span_id": t1, "name": f"tool:{tool}"}
    assert boxes["lead"]["tokens_in"] == 7
    assert boxes["lead"]["own"]["tokens_in"] == 0


@pytest.mark.parametrize("tool", ["Task", "Agent"])
def test_nested_shape_with_any_tool_name(client: TestClient, tool: str) -> None:
    b = Builder(RUN)
    root = b.run("r")
    lead = b.agent(root, "lead")
    worker = b.agent(b.tool(lead, tool), "worker")
    b.llm(worker, 10, 1)
    post(client, b.spans)
    boxes = by_name(agents(client))
    assert boxes["worker"]["parent"] == lead and boxes["lead"]["tokens_in"] == 10


# -- own vs inclusive ------------------------------------------------------------------


def nested_heavy_child(b: Builder) -> dict[str, str]:
    """lead (own 1,100) -> worker (own 50,500) -> helper (own 2,200); plus a sibling
    "solo" (own 20,000) at the top level and 300 tokens directly in the run."""
    root = b.run("r")
    b.llm(root, 200, 100)
    lead = b.agent(root, "lead")
    b.llm(lead, 1_000, 100, cache_read=800)
    worker = b.agent(b.tool(lead, "Agent"), "worker")
    b.llm(worker, 50_000, 500, cache_read=45_000, cache_write=1_000)
    b.tool(worker, "Bash", status="error")
    helper = b.agent(b.tool(worker, "Agent"), "helper")
    b.llm(helper, 2_000, 200)
    solo = b.agent(root, "solo")
    b.llm(solo, 19_000, 1_000)
    return {"root": root, "lead": lead, "worker": worker, "helper": helper, "solo": solo}


def test_own_and_inclusive_totals(client: TestClient) -> None:
    b = Builder(RUN)
    nested_heavy_child(b)
    post(client, b.spans)
    view = agents(client)
    boxes = by_name(view)
    lead, worker, helper = boxes["lead"], boxes["worker"], boxes["helper"]
    # Inclusive at the top level, own (without sub-agents' subtrees) under "own".
    assert (lead["tokens_in"], lead["tokens_out"], lead["tokens"]) == (53_000, 800, 53_800)
    assert (lead["own"]["tokens_in"], lead["own"]["tokens_out"]) == (1_000, 100)
    assert lead["own"]["tokens"] == 1_100 and lead["own"]["llm_calls"] == 1
    assert lead["own"]["tool_calls"] == 1  # its launching tool call is its own
    assert lead["own"]["tokens_cache_read"] == 800 and lead["tokens_cache_read"] == 45_800
    assert lead["own"]["errors"] == 0 and lead["errors"] == 1
    assert worker["tokens"] == 52_700 and worker["own"]["tokens"] == 50_500
    assert worker["own"]["tokens_cache_write"] == 1_000 and worker["own"]["errors"] == 1
    assert worker["own"]["tokens_new_input"] == 4_000
    assert helper["tokens"] == helper["own"]["tokens"] == 2_200
    main = view["agents"][0]
    assert main["tokens"] == 74_100 and main["own"]["tokens"] == 300
    # Shares of the run's tokens (0-1): inclusive and own.
    assert main["share"] == 1.0
    assert lead["share"] == round(53_800 / 74_100, 4)
    assert lead["own_share"] == round(1_100 / 74_100, 4)
    assert worker["own_share"] == round(50_500 / 74_100, 4)
    # Own totals of every box add up to the run's.
    for key in ("tokens_in", "tokens_out", "llm_calls", "tool_calls", "span_count"):
        assert sum(b["own"][key] for b in view["agents"]) == main[key], key
    assert_main_matches_run(client, view)


def test_own_totals_with_all_nodes_count_plain_nodes_as_their_agents(
    client: TestClient,
) -> None:
    b = Builder(RUN)
    root = b.run("r")
    lead = b.agent(root, "lead")
    step = b.span(lead, "node", "plan", attrs={A.NODE_NAME: "plan"})
    b.llm(step, 400, 40)
    worker = b.agent(b.tool(step, "Agent"), "worker")
    b.llm(worker, 9_000, 90)
    post(client, b.spans)
    for all_nodes in (False, True):
        boxes = by_name(agents(client, all_nodes=str(all_nodes).lower()))
        assert boxes["lead"]["own"]["tokens"] == 440, all_nodes
        assert boxes["lead"]["tokens"] == 9_530
        assert boxes["worker"]["parent"] == lead or boxes["worker"]["parent"] == step
    boxes = by_name(agents(client, all_nodes="true"))
    assert boxes["plan"]["type"] == "node" and boxes["plan"]["own"]["tokens"] == 440


def test_token_sort_uses_own_tokens(client: TestClient) -> None:
    b = Builder(RUN)
    ids = nested_heavy_child(b)
    post(client, b.spans)
    order = [x["name"] for x in agents(client, sort="tokens")["agents"] if x["parent"] == "main"]
    # lead's inclusive 53,800 beats solo's 20,000, but its own 1,100 doesn't.
    assert order == ["solo", "lead"]
    start = [x["name"] for x in agents(client)["agents"] if x["parent"] == "main"]
    assert start == ["lead", "solo"]
    assert by_name(agents(client))["worker"]["parent"] == ids["lead"]


def test_dangling_self_and_cyclic_launch_ids_fall_back_to_main(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    b.agent(root, "dangling", launch="f" * 16)
    b.agent(root, "malformed", launch="not-a-span-id")
    self_id = b.new_id()
    b.agent(root, "self", launch=self_id, span_id=self_id)
    # A launched from inside B, B launched from inside A.
    a_id, b_id = b.new_id(), b.new_id()
    in_a, in_b = b.new_id(), b.new_id()
    b.agent(root, "cycle-a", launch=in_b, span_id=a_id)
    b.agent(root, "cycle-b", launch=in_a, span_id=b_id)
    b.tool(a_id, "Task", status="ok")
    b.spans[-1]["span_id"] = in_a
    b.tool(b_id, "Task")
    b.spans[-1]["span_id"] = in_b
    post(client, b.spans)
    view = agents(client)
    boxes = by_name(view)
    assert boxes["dangling"]["parent"] == "main"
    assert boxes["dangling"]["launched_from"] is None
    assert boxes["malformed"]["parent"] == "main"
    assert boxes["self"]["parent"] == "main"
    parents = {boxes["cycle-a"]["parent"], boxes["cycle-b"]["parent"]}
    assert "main" in parents  # the loop is broken, both are shown
    assert view["agent_count"] == 5
    assert_main_matches_run(client, view)


def test_parent_span_cycles_dont_hang(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    x, y = b.new_id(), b.new_id()
    b.span(y, "tool", "x", span_id=x)
    b.span(x, "node", "agent:y", span_id=y, attrs={A.AGENT_NAME: "y"})
    b.llm(root, 3, 1)
    post(client, b.spans)
    view = agents(client)
    assert view["agent_count"] == 1
    assert_main_matches_run(client, view)


# -- running and orphaned spans --------------------------------------------------------


def test_spans_waiting_for_their_agent_node_form_a_running_box(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r", ended=False)
    missing = b.new_id()
    step = b.tool(missing, "Read")
    b.llm(step, 40, 4, cache_read=30)
    b.tool(missing, "Bash", status="error")
    other = b.new_id()
    b.llm(other, 7, 1)
    b.llm(root, 1, 1)
    post(client, b.spans)
    view = agents(client)
    pending = [box for box in view["agents"] if box["type"] == "pending"]
    assert view["pending_count"] == 2 and len(pending) == 2
    box = next(p for p in pending if p["span_id"] == missing)
    assert box["id"] == f"pending:{missing}" and box["parent"] == "main"
    assert box["status"] == "running" and box["name"] is None
    assert (box["tokens_in"], box["llm_calls"], box["tool_calls"], box["errors"]) == (40, 1, 2, 1)
    assert box["tokens_cache_read"] == 30 and box["tokens_new_input"] == 10
    assert box["duration_ms"] is not None
    # Never dropped from the run's roll-up.
    assert_main_matches_run(client, view)
    # Once the agent node arrives, the group becomes that agent.
    late = Builder(RUN)
    late._prefix = "late"
    late.agent(root, "late-agent", span_id=missing)
    post(client, late.spans)
    view = agents(client)
    boxes = by_name(view)
    assert view["pending_count"] == 1
    assert boxes["late-agent"]["tokens_in"] == 40 and boxes["late-agent"]["status"] == "ok"


def test_pending_group_is_unknown_once_the_run_ended(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    b.llm(b.new_id(), 5, 1)
    b.llm(root, 1, 1)
    post(client, b.spans)
    pending = [box for box in agents(client)["agents"] if box["type"] == "pending"]
    assert [p["status"] for p in pending] == ["unknown"]


def test_unended_agent_node_is_running(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r", ended=False)
    b.agent(root, "busy", ended=False)
    post(client, b.spans)
    assert by_name(agents(client))["busy"]["status"] == "running"


# -- status, errors, roll-ups ----------------------------------------------------------


def test_status_and_distinct_failures(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    bad = b.agent(root, "bad", status="error", message="boom")
    b.span(bad, "tool", "t1", status="error", attrs={A.FAILURE_ID: "f1"})
    b.span(bad, "error", "e", status="error", attrs={A.FAILURE_ID: "f1"})
    shaky = b.agent(root, "shaky")
    b.tool(shaky, "flaky", status="error")
    b.agent(root, "unset", status="unset")
    post(client, b.spans)
    view = agents(client)
    boxes = by_name(view)
    assert boxes["bad"]["status"] == "error" and boxes["bad"]["status_message"] == "boom"
    assert boxes["bad"]["errors"] == 2 and boxes["bad"]["error_events"] == 3
    assert boxes["shaky"]["status"] == "ok" and boxes["shaky"]["errors"] == 1
    assert boxes["unset"]["status"] == "unknown"
    assert_main_matches_run(client, view)


def test_ten_agent_run(client: TestClient) -> None:
    spans, ids = ten_agent_run(RUN, CHILD)
    post(client, spans)
    view = agents(client)
    assert view["agent_count"] == 10 and view["pending_count"] == 1
    assert view["child_run_count"] == 1
    boxes = by_name(view)
    assert boxes["test-runner"]["status"] == "error"
    assert boxes["db-migrator"]["parent"] == ids["implementer"]
    assert boxes["docs-writer"]["parent"] == ids["implementer"]
    assert boxes["dependency-scan"]["parent"] == ids["security-audit"]
    assert boxes["general-purpose"]["parent"] == "main"
    assert boxes["general-purpose"]["task"] == f"Summarise findings {XSS}"
    child = boxes["lint-fix (sub-run)"]
    assert child["type"] == "run" and child["parent"] == ids["code-reviewer"]
    assert child["run_id"] == CHILD and child["tokens_in"] == 12_000
    # Child runs keep their own totals and are not added to the parent's.
    assert_main_matches_run(client, view)
    reviewer = boxes["code-reviewer"]
    assert reviewer["tokens_in"] == 72_000
    # Sorting changes sibling order only.
    by_tokens = agents(client, sort="tokens")
    top_level = [b["name"] for b in by_tokens["agents"] if b["parent"] == "main"]
    # Own tokens: Explore (127.8k) before implementer (own 113.6k, inclusive 377.1k).
    assert top_level[:2] == ["Explore", "implementer"]
    impl = boxes["implementer"]
    assert impl["tokens"] == 377_100 and impl["own"]["tokens"] == 113_600
    assert boxes["db-migrator"]["own"]["tokens"] == 247_600 > impl["own"]["tokens"]
    assert boxes["db-migrator"]["launched_from"]["name"] == "tool:Agent"
    assert child["share"] is None and child["own"]["tokens_in"] == 12_000
    errors_first = agents(client, sort="errors")
    assert next(b["name"] for b in errors_first["agents"] if b["parent"] == "main") == "test-runner"


def test_cache_counts_null_when_not_reported(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    a = b.agent(root, "no-cache")
    b.llm(a, 100, 10)
    c = b.agent(root, "zero-cache")
    b.llm(c, 100, 10, cache_read=0)
    post(client, b.spans)
    boxes = by_name(agents(client))
    assert boxes["no-cache"]["tokens_cache_read"] is None
    assert boxes["no-cache"]["tokens_new_input"] is None
    assert boxes["zero-cache"]["tokens_cache_read"] == 0
    assert boxes["zero-cache"]["tokens_cache_write"] is None
    assert boxes["zero-cache"]["tokens_new_input"] == 100


def test_cache_counts_larger_than_input_are_flagged(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    a = b.agent(root, "odd")
    b.llm(a, 100, 10, cache_read=90, cache_write=50)
    post(client, b.spans)
    box = by_name(agents(client))["odd"]
    assert box["tokens_new_input"] == 0 and box["cache_counts_exceed_input"] is True


# -- API rules -------------------------------------------------------------------------


def test_404_like_the_run_endpoint(client: TestClient) -> None:
    for run_id in ("0" * 32, "not-a-run-id", "A" * 32):
        assert client.get(f"/v1/runs/{run_id}").status_code == 404
        response = client.get(f"/v1/runs/{run_id}/agents")
        assert response.status_code == 404
        assert response.json() == {"detail": "run not found"}


def test_invalid_sort_is_422(client: TestClient) -> None:
    b = Builder(RUN)
    b.run("r")
    post(client, b.spans)
    assert client.get(f"/v1/runs/{RUN}/agents", params={"sort": "cost"}).status_code == 422


def test_needs_read_permission(engine: Engine) -> None:
    ingest_key = "ingest-key-0123456789abcdef0123456789"
    read_key = "read-key-0123456789abcdef0123456789"
    keys = parse_api_keys(f"{ingest_key}:ingest,{read_key}:read")
    client = TestClient(create_app(engine, Settings(api_key=TEST_KEY, scoped_keys=keys)))
    b = Builder(RUN)
    b.run("r")
    url = f"/v1/runs/{RUN}/agents"
    headers = {"Authorization": f"Bearer {ingest_key}"}
    assert client.post("/v1/spans", json={"spans": b.spans}, headers=headers).status_code == 202
    assert client.get(url).status_code == 401
    assert client.get(url, headers=headers).status_code == 403
    assert client.get(url, headers={"Authorization": f"Bearer {read_key}"}).status_code == 200
    assert client.get(url, headers={"Authorization": f"Bearer {TEST_KEY}"}).status_code == 200


def test_413_above_the_cap(engine: Engine) -> None:
    client = TestClient(
        create_app(engine, Settings(api_key=TEST_KEY, max_agent_view_spans=3)),
        headers={"Authorization": f"Bearer {TEST_KEY}"},
    )
    b = Builder(RUN)
    root = b.run("r")
    for _ in range(3):
        b.llm(root, 1, 1)
    post(client, b.spans)
    response = client.get(f"/v1/runs/{RUN}/agents")
    assert response.status_code == 413
    assert "AGENTFLIGHT_MAX_AGENT_VIEW_SPANS" in response.json()["detail"]
    ui = TestClient(create_app(engine, Settings(auth_disabled=True, max_agent_view_spans=3)))
    page = ui.get(f"/ui/runs/{RUN}/agents")
    assert page.status_code == 413
    assert "too large for the agents view" in page.text
    assert "Traceback" not in page.text
    assert "4 spans" in page.text and "at most 3 spans" in page.text


def test_cap_setting_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENTFLIGHT_AUTH_DISABLED", "true")
    assert Settings.from_env().max_agent_view_spans == 50_000
    monkeypatch.setenv("AGENTFLIGHT_MAX_AGENT_VIEW_SPANS", "123")
    assert Settings.from_env().max_agent_view_spans == 123
    monkeypatch.setenv("AGENTFLIGHT_MAX_AGENT_VIEW_SPANS", "0")
    with pytest.raises(RuntimeError, match="AGENTFLIGHT_MAX_AGENT_VIEW_SPANS"):
        Settings.from_env().validate()


def test_child_runs_beyond_fifty_are_counted(client: TestClient) -> None:
    b = Builder(RUN)
    root = b.run("r")
    post(client, b.spans)
    spans = []
    for i in range(52):
        child = Builder(f"{i:032x}")
        child.run(f"c{i}", parent=(RUN, root))
        spans += child.spans
    post(client, spans)
    view = agents(client)
    assert view["child_run_count"] == 52 and view["child_runs_shown"] == 50
    assert view["agent_count"] == 0
    assert sum(1 for box in view["agents"] if box["type"] == "run") == 50
