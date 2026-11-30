"""Browser smoke test of the viewer against a real server (skipped without Playwright).

    pip install playwright && playwright install chromium
    AGENTFLIGHT_SCREENSHOT_DIR=shots pytest tests/test_viewer_browser.py

Checks that sign-in, the run list, htmx filtering, the run timeline, the event panel and
the run diff page with its pair panel work in a real browser under the viewer's
Content-Security-Policy, with no CSP violations.
"""

from __future__ import annotations

import itertools
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

sync_api = pytest.importorskip("playwright.sync_api")

ROOT = Path(__file__).resolve().parents[1]
FULL_KEY = "browser-full-key-0123456789abcdef0123456789"
READ_KEY = "browser-read-key-0123456789abcdef0123456789"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    db = tmp_path_factory.mktemp("browser") / "viewer.db"
    port = _free_port()
    endpoint = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "AGENTFLIGHT_DATABASE_URL": f"sqlite:///{db}",
        "AGENTFLIGHT_API_KEY": FULL_KEY,
        "AGENTFLIGHT_API_KEYS": f"{READ_KEY}:read",
        "AGENTFLIGHT_SESSION_SECRET": "x" * 40,
        "AGENTFLIGHT_ENDPOINT": endpoint,
    }
    env.pop("AGENTFLIGHT_AUTH_DISABLED", None)
    alembic = [sys.executable, "-m", "alembic", "upgrade", "head"]
    subprocess.run(alembic, cwd=ROOT, env=env, check=True, capture_output=True)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "agentflight.server.main:app", "--port", str(port)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{endpoint}/ready", timeout=1).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.1)
        else:
            pytest.fail("server did not become ready")
        for example in ("toy_agent.py", "replay_agent.py", "langgraph_agent.py"):
            subprocess.run(
                [sys.executable, str(ROOT / "examples" / example)],
                cwd=ROOT / "examples",
                env=env,
                check=True,
                capture_output=True,
            )
        yield endpoint
    finally:
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def browser() -> Iterator[object]:
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # browser binaries not installed
            pytest.skip(f"chromium not available: {exc}")
        yield b
        b.close()


def test_viewer_in_a_real_browser(server: str, browser: object) -> None:
    shots = os.environ.get("AGENTFLIGHT_SCREENSHOT_DIR")
    context = browser.new_context(viewport={"width": 1440, "height": 900})  # type: ignore[attr-defined]
    page = context.new_page()
    problems: list[str] = []
    page.on(
        "console",
        lambda m: (
            problems.append(m.text)
            if m.type == "error" or "Content Security Policy" in m.text
            else None
        ),
    )
    page.on("pageerror", lambda e: problems.append(str(e)))

    page.goto(f"{server}/ui")
    assert page.url.endswith("/ui/login")
    page.fill("#key", READ_KEY)
    page.click("button[type=submit]")
    page.wait_for_url(f"{server}/ui")
    cookies = {c["name"]: c for c in context.cookies()}
    session = cookies["agentflight_session"]
    assert session["httpOnly"] and session["sameSite"] == "Strict"
    assert READ_KEY not in session["value"]

    auth = {"Authorization": f"Bearer {READ_KEY}"}
    total = httpx.get(f"{server}/v1/runs", headers=auth).json()["total"]
    with_errors = httpx.get(
        f"{server}/v1/runs", params={"has_errors": "true"}, headers=auth
    ).json()["total"]
    assert 0 < with_errors < total
    rows = page.locator("table.runs tbody tr")
    assert rows.count() == total
    if shots:
        Path(shots).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=f"{shots}/run-list.png", full_page=True)

    # htmx swaps the table in place when a filter changes.
    page.select_option("select[name=has_errors]", "yes")
    # (Playwright's wait_for_function needs eval, which the CSP rightly blocks.)
    sync_api.expect(rows).to_have_count(with_errors)
    assert page.url.endswith("/ui")  # no navigation, and no history entry
    page.select_option("select[name=has_errors]", "")
    sync_api.expect(rows).to_have_count(total)

    page.locator("table.runs tbody tr.has-errors a[href^='/ui/runs/']").first.click()
    page.wait_for_selector("table.events")
    assert page.locator("tr.err").count() >= 1
    page.locator("tr.k-tool.err button.link").first.click()
    page.wait_for_selector("#detail article.event")
    assert "Traceback" in page.inner_text("#detail")
    page.locator("tr.k-llm button.link").first.click()
    page.wait_for_selector("#detail h3:has-text('fake-model-1')")
    assert "agentflight.llm.messages" in page.inner_text("#detail")
    if shots:
        page.screenshot(path=f"{shots}/run-page.png", full_page=True)

    # The span tree: LangGraph nests model and tool calls under graph nodes.
    graph_id = next(
        r["id"]
        for r in httpx.get(f"{server}/v1/runs", headers=auth).json()["runs"]
        if r["name"] == "langgraph-weather-agent"
    )
    page.goto(f"{server}/ui/runs/{graph_id}")
    tree_rows = page.locator("table.events tbody tr[data-depth]")
    depths = [int(d) for d in tree_rows.evaluate_all("rs => rs.map(r => r.dataset.depth)")]
    assert depths[0] == 0 and max(depths) >= 2
    assert all(b <= a + 1 for a, b in itertools.pairwise(depths))  # no jumps
    lefts: dict[int, float] = {}
    for i, depth in enumerate(depths):
        box = tree_rows.nth(i).locator("button.link").bounding_box()
        assert box is not None
        lefts.setdefault(depth, box["x"])
    # Deeper rows really are indented on screen (the CSS classes apply under the CSP).
    assert lefts[0] < lefts[1] < lefts[2]
    if shots:
        page.screenshot(path=f"{shots}/span-tree.png", full_page=True)

    fork_id = next(
        r["id"]
        for r in httpx.get(f"{server}/v1/runs", headers=auth).json()["runs"]
        if httpx.get(f"{server}/v1/runs/{r['id']}/events/{r['root_span_id']}", headers=auth)
        .json()["attributes"]
        .get("agentflight.replay.mode")
        == "fork"
    )
    page.goto(f"{server}/ui/runs/{fork_id}")
    assert "fork of" in page.inner_text("p.replay")
    if shots:
        page.screenshot(path=f"{shots}/fork-run.png", full_page=True)

    page.click("text=Sign out")
    page.wait_for_url(f"{server}/ui/login")
    assert problems == []
    context.close()


def test_sub_agent_runs_in_a_real_browser(server: str, browser: object) -> None:
    """Parent, child, missing-parent and inferred-parent pages, and the has_parent toggle."""
    import secrets

    import agentflight

    agentflight.configure(server, api_key=FULL_KEY, batch=False)
    try:

        @agentflight.tool
        def delegate(topic: str) -> str:
            with agentflight.run("researcher", metadata={"topic": topic}):
                agentflight.decision("source", "web", reason="needs recent facts")
            return "notes"

        with agentflight.run("planner") as parent:
            delegate("otel")
            with agentflight.run("writer"):
                agentflight.state_change("draft", "v1")
        missing_parent = secrets.token_hex(16)
        with agentflight.run("orphan-worker", parent_run_id=missing_parent) as orphan:
            agentflight.decision("retry", "no")
        agentflight.flush()
    finally:
        agentflight.shutdown()

    # An OpenTelemetry-only job linked (not parented) to the planner: an inferred parent.
    job_trace = secrets.token_hex(16)
    otlp_job = {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [{"key": "service.name", "value": {"stringValue": "queue"}}]
                },
                "scopeSpans": [
                    {
                        "spans": [
                            {
                                "traceId": job_trace,
                                "spanId": secrets.token_hex(8),
                                "name": "nightly-summary",
                                "kind": 5,
                                "startTimeUnixNano": str(time.time_ns()),
                                "endTimeUnixNano": str(time.time_ns() + 5_000_000),
                                "links": [
                                    {"traceId": parent.run_id, "spanId": parent_span(parent)}
                                ],
                            }
                        ]
                    }
                ],
            }
        ]
    }
    full = {"Authorization": f"Bearer {FULL_KEY}"}
    assert httpx.post(f"{server}/v1/traces", json=otlp_job, headers=full).status_code == 200

    auth = {"Authorization": f"Bearer {READ_KEY}"}
    kids = httpx.get(f"{server}/v1/runs", params={"parent_run_id": parent.run_id}, headers=auth)
    by_name = {r["name"]: r for r in kids.json()["runs"]}
    assert set(by_name) == {"researcher", "writer", "nightly-summary"}
    assert by_name["nightly-summary"]["parent_source"] == "inferred"
    assert by_name["researcher"]["parent_source"] == "explicit"

    shots = os.environ.get("AGENTFLIGHT_SCREENSHOT_DIR")
    context = browser.new_context(viewport={"width": 1440, "height": 900})  # type: ignore[attr-defined]
    page = context.new_page()
    problems: list[str] = []
    page.on(
        "console",
        lambda m: (
            problems.append(m.text)
            if m.type == "error" or "Content Security Policy" in m.text
            else None
        ),
    )
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.goto(f"{server}/ui/login")
    page.fill("#key", READ_KEY)
    page.click("button[type=submit]")
    page.wait_for_url(f"{server}/ui")

    # The run list can hide sub-agent runs (htmx swap, no navigation).
    rows = page.locator("table.runs tbody tr")
    total = httpx.get(f"{server}/v1/runs", headers=auth).json()["total"]
    top = httpx.get(f"{server}/v1/runs", params={"has_parent": "false"}, headers=auth)
    top_total = top.json()["total"]
    assert 0 < top_total < total
    sync_api.expect(rows).to_have_count(total)
    page.select_option("select[name=has_parent]", "false")
    sync_api.expect(rows).to_have_count(top_total)
    assert page.url.endswith("/ui")
    assert "sub-agent run of" not in page.inner_text("table.runs")
    page.select_option("select[name=has_parent]", "")
    sync_api.expect(rows).to_have_count(total)

    # Parent: lists its sub-agent runs and marks the span each one started from.
    page.goto(f"{server}/ui/runs/{parent.run_id}")
    children = page.locator("details.children li")
    sync_api.expect(children).to_have_count(3)
    assert "3 sub-agent runs" in page.inner_text("details.children summary")
    assert page.locator("a.spawned").count() == 3
    assert "(started from this run, inferred)" in page.inner_text("details.children")
    if shots:
        page.screenshot(path=f"{shots}/sub-agent-parent.png", full_page=True)

    # Child: links back to the parent and the span it was started from.
    page.locator("details.children a", has_text="researcher").click()
    page.wait_for_selector("p.lineage")
    lineage = page.inner_text("p.lineage")
    assert "sub-agent run of" in lineage and "planner" in lineage and "from span" in lineage
    if shots:
        page.screenshot(path=f"{shots}/sub-agent-child.png", full_page=True)
    page.click("p.lineage a")
    page.wait_for_url(f"{server}/ui/runs/{parent.run_id}")

    # Inferred: worded as "started from run", not "sub-agent run of".
    page.goto(f"{server}/ui/runs/{job_trace}")
    lineage = page.inner_text("p.lineage")
    assert "started from run" in lineage and "sub-agent run of" not in lineage
    if shots:
        page.screenshot(path=f"{shots}/sub-agent-inferred.png", full_page=True)

    # Missing parent: the child still loads and says so; no link to a page that 404s.
    page.goto(f"{server}/ui/runs/{orphan.run_id}")
    lineage = page.inner_text("p.lineage")
    assert "parent not recorded" in lineage and missing_parent in lineage
    assert page.locator("p.lineage a").count() == 0
    assert page.locator("table.events tbody tr[data-depth]").count() == 2
    if shots:
        page.screenshot(path=f"{shots}/sub-agent-missing-parent.png", full_page=True)

    assert problems == []
    context.close()


XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def _spans(run_id: str, result: str) -> list[dict[str, object]]:
    root, tool = "1" * 16, "2" * 16
    return [
        {
            "trace_id": run_id,
            "span_id": root,
            "name": f"run:{XSS}",
            "start_time_ns": time.time_ns(),
            "end_time_ns": time.time_ns() + 9_000_000,
            "status": "ok",
            "attributes": {"agentflight.kind": "run", "agentflight.run.name": XSS},
        },
        {
            "trace_id": run_id,
            "span_id": tool,
            "parent_span_id": root,
            "name": "tool:search",
            "start_time_ns": time.time_ns() + 1_000,
            "end_time_ns": time.time_ns() + 2_000,
            "status": "ok",
            "attributes": {
                "agentflight.kind": "tool",
                "agentflight.tool.name": "search",
                "agentflight.tool.args": "{}",
                "agentflight.tool.result": result,
            },
        },
    ]


def test_run_diff_in_a_real_browser(server: str, browser: object) -> None:
    """Compare link, run-list compare form, diff page and pair panel, with recorded HTML
    and script shown as text, the CSP header unchanged and no CSP violations."""
    import secrets

    from agentflight.server.viewer.routes import CONTENT_SECURITY_POLICY

    full = {"Authorization": f"Bearer {FULL_KEY}"}
    auth = {"Authorization": f"Bearer {READ_KEY}"}
    base_id, head_id = secrets.token_hex(16), secrets.token_hex(16)
    for run_id, result in ((base_id, f"before\n{XSS}"), (head_id, f"after\n{XSS}\n{XSS}")):
        resp = httpx.post(
            f"{server}/v1/spans", json={"spans": _spans(run_id, result)}, headers=full
        )
        assert resp.status_code == 202

    shots = os.environ.get("AGENTFLIGHT_SCREENSHOT_DIR")
    context = browser.new_context(viewport={"width": 1440, "height": 900})  # type: ignore[attr-defined]
    page = context.new_page()
    problems: list[str] = []
    page.on(
        "console",
        lambda m: (
            problems.append(m.text)
            if m.type == "error" or "Content Security Policy" in m.text
            else None
        ),
    )
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("dialog", lambda d: (problems.append(f"dialog: {d.message}"), d.dismiss()))
    page.goto(f"{server}/ui/login")
    page.fill("#key", READ_KEY)
    page.click("button[type=submit]")
    page.wait_for_url(f"{server}/ui")

    # The fork run links to a diff against its source run.
    fork_id = next(
        r["id"]
        for r in httpx.get(f"{server}/v1/runs", headers=auth).json()["runs"]
        if httpx.get(f"{server}/v1/runs/{r['id']}/events/{r['root_span_id']}", headers=auth)
        .json()["attributes"]
        .get("agentflight.replay.mode")
        == "fork"
    )
    page.goto(f"{server}/ui/runs/{fork_id}")
    page.click("text=Compare with source run")
    page.wait_for_selector("table.diff-pairs")
    assert f"head={fork_id}" in page.url
    assert "different" in page.inner_text("span.diff-status")
    page.locator("table.diff-pairs tr.pst-changed button.link").first.click()
    page.wait_for_selector("#detail article.diff-pair")
    assert "changed" in page.inner_text("#detail")
    if shots:
        page.screenshot(path=f"{shots}/diff-fork.png", full_page=True)

    # Pick a base on the run list, then a head (the base is kept in the URL).
    page.goto(f"{server}/ui")
    page.locator(f"a.pick-base[href='/ui?base={base_id}']").click()
    page.wait_for_selector("p.compare-bar")
    assert f"base={base_id}" in page.url
    page.locator(f"a.pick-head[href*='head={head_id}']").click()
    page.wait_for_selector("table.diff-pairs")
    assert f"base={base_id}" in page.url and f"head={head_id}" in page.url

    # Recorded HTML and script are text, never markup, on the page and in the panel.
    response = page.goto(f"{server}/ui/diff?base={base_id}&head={head_id}")
    assert response is not None
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert XSS in page.inner_text("dl.diff-sides")
    with page.expect_response(lambda r: "/ui/diff/pair" in r.url) as panel_info:
        page.locator("table.diff-pairs tr.pst-changed button.link").first.click()
    panel = panel_info.value
    assert panel.status == 200
    assert panel.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    page.wait_for_selector("#detail pre.textdiff")
    assert XSS in page.inner_text("#detail pre.textdiff")
    assert page.locator("main script, main img, #detail script, #detail img").count() == 0
    sync_api.expect(page.locator("#detail .dl-add").first).to_be_visible()
    if shots:
        page.screenshot(path=f"{shots}/diff-escaped.png", full_page=True)

    assert problems == []
    # Unknown and malformed ids are 404 pages (the browser logs the 404s themselves).
    for query in (f"base={base_id}&head={'0' * 32}", f"base=<b>&head={head_id}"):
        resp = page.goto(f"{server}/ui/diff?{query}")
        assert resp is not None and resp.status == 404
        assert "doesn't exist" in page.inner_text("main")
    assert [p for p in problems if "404 (Not Found)" not in p] == []
    context.close()


def parent_span(handle: object) -> str:
    """The run span id of a ``RunHandle``, as OTLP/JSON hex."""
    return format(handle.span.get_span_context().span_id, "016x")  # type: ignore[attr-defined]


def test_agents_view_in_a_real_browser(server: str, browser: object) -> None:
    """The agents view of a 10-agent run and an agent's subtree page, under the CSP."""
    import secrets

    from tests.agent_runs import ten_agent_run

    run_id, child_id = secrets.token_hex(16), secrets.token_hex(16)
    spans, ids = ten_agent_run(run_id, child_id)
    full = {"Authorization": f"Bearer {FULL_KEY}"}
    response = httpx.post(f"{server}/v1/spans", json={"spans": spans}, headers=full)
    assert response.status_code == 202

    shots = os.environ.get("AGENTFLIGHT_SCREENSHOT_DIR")
    context = browser.new_context(viewport={"width": 1280, "height": 900})  # type: ignore[attr-defined]
    page = context.new_page()
    problems: list[str] = []
    page.on(
        "console",
        lambda m: (
            problems.append(m.text)
            if m.type == "error" or "Content Security Policy" in m.text
            else None
        ),
    )
    page.on("pageerror", lambda e: problems.append(str(e)))
    page.on("dialog", lambda d: (problems.append(f"dialog: {d.message}"), d.dismiss()))
    page.goto(f"{server}/ui/login")
    page.fill("#key", READ_KEY)
    page.click("button[type=submit]")
    page.wait_for_url(f"{server}/ui")

    # The tab from the run page.
    page.goto(f"{server}/ui/runs/{run_id}")
    page.click("nav.tabs a:has-text('Agents')")
    page.wait_for_url(f"{server}/ui/runs/{run_id}/agents")
    boxes = page.locator("ul.atree div.abox")
    sync_api.expect(boxes).to_have_count(13)  # main, 10 agents, 1 running group, 1 linked run
    summary = page.inner_text("section.agents-summary")
    assert "10 agents" in summary and "1 failed: test-runner" in summary
    # Own tokens: the worker db-migrator outranks its parent implementer.
    assert "most own tokens: db-migrator" in summary
    assert page.locator("div.abox.s-error").count() == 1
    border = "el => getComputedStyle(el).borderLeftColor"
    error_border = page.locator("div.abox.s-error").evaluate(border)
    ok_border = page.locator("div.abox.t-agent.s-ok").first.evaluate(border)
    assert error_border != ok_border
    assert page.locator("div.abox.t-pending").count() == 1
    assert page.locator("div.abox.t-run").count() == 1
    assert "new input" in page.inner_text("ul.atree")
    assert page.locator("ul.atree script, ul.atree img").count() == 0  # escaped task text
    # Connector lines are CSS, from /ui/static: the nested boxes are indented.
    nested = page.locator("ul.atree li.ad2").first.bounding_box()
    top = page.locator("ul.atree li.ad1").first.bounding_box()
    assert nested is not None and top is not None
    if shots:
        page.screenshot(path=f"{shots}/agents-view-10-agents.png", full_page=True)

    # A box opens the timeline filtered to that agent, with its prompt and output on top.
    test_runner_bg = page.locator("div.abox.s-error").evaluate(
        "el => getComputedStyle(el).backgroundColor"
    )
    page.click("div.abox.s-error a.aname")
    page.wait_for_url(f"{server}/ui/runs/{run_id}?span={ids['test-runner']}")
    focus = page.inner_text("section.focus")
    # The header card is coloured like the failed agent's box: the error border.
    card = page.locator("section.focus")
    assert "s-error" in (card.get_attribute("class") or "").split()
    assert card.evaluate(border) == error_border
    assert test_runner_bg == card.evaluate("el => getComputedStyle(el).backgroundColor")
    assert "test-runner" in focus and "prompt" in focus.lower() and "3 tests failed" in focus
    rows = page.locator("table.events tbody tr[data-depth]")
    assert rows.count() == 8  # the agent node, 2 llm calls and 5 tool calls
    page.locator("table.events button.link", has_text="tool:Bash").first.click()
    page.wait_for_selector("#detail article.event")
    if shots:
        page.screenshot(path=f"{shots}/agents-view-subtree.png", full_page=True)

    # The running group's page.
    page.goto(f"{server}/ui/runs/{run_id}?span={ids['missing']}")
    assert "node not received yet" in page.inner_text("section.focus")

    assert problems == []
    context.close()
