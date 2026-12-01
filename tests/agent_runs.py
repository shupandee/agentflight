"""Span builders for agents-view tests, the browser test and its screenshot."""

from __future__ import annotations

import itertools
from typing import Any

XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


class Builder:
    """Builds ingest-API spans for one run with readable helpers."""

    def __init__(self, run_id: str, start_ns: int = 1_700_000_000_000_000_000) -> None:
        self.run_id = run_id
        self.spans: list[dict[str, Any]] = []
        self._ids = itertools.count(1)
        self._clock = start_ns
        self._prefix = run_id[:4]

    def new_id(self) -> str:
        return f"{self._prefix}{next(self._ids):012x}"

    def span(
        self,
        parent: str | None,
        kind: str,
        name: str,
        *,
        status: str = "ok",
        attrs: dict[str, Any] | None = None,
        duration_ms: float = 50,
        span_id: str | None = None,
        ended: bool = True,
        status_message: str | None = None,
    ) -> str:
        span_id = span_id or self.new_id()
        self._clock += 1_000_000
        start = self._clock
        out: dict[str, Any] = {
            "trace_id": self.run_id,
            "span_id": span_id,
            "parent_span_id": parent,
            "name": name,
            "start_time_ns": start,
            "end_time_ns": start + int(duration_ms * 1_000_000) if ended else None,
            "status": status,
            "attributes": {"agentflight.kind": kind, **(attrs or {})},
        }
        if status_message is not None:
            out["status_message"] = status_message
        self.spans.append(out)
        return span_id

    def run(self, name: str, *, ended: bool = True, parent: tuple[str, str] | None = None) -> str:
        attrs: dict[str, Any] = {"agentflight.run.name": name}
        if parent is not None:
            attrs["agentflight.run.parent_run_id"] = parent[0]
            attrs["agentflight.run.parent_span_id"] = parent[1]
        return self.span(None, "run", f"run:{name}", attrs=attrs, duration_ms=600_000, ended=ended)

    def llm(
        self,
        parent: str,
        tokens_in: int,
        tokens_out: int,
        *,
        cache_read: int | None = None,
        cache_write: int | None = None,
        model: str = "claude-sonnet-4",
    ) -> str:
        attrs: dict[str, Any] = {
            "agentflight.llm.model": model,
            "agentflight.llm.tokens_in": tokens_in,
            "agentflight.llm.tokens_out": tokens_out,
            "agentflight.llm.messages": '[{"role": "user", "content": "..."}]',
        }
        if cache_read is not None:
            attrs["agentflight.llm.cache_read_tokens"] = cache_read
        if cache_write is not None:
            attrs["agentflight.llm.cache_write_tokens"] = cache_write
        return self.span(parent, "llm", f"llm:{model}", attrs=attrs, duration_ms=900)

    def tool(
        self, parent: str, name: str, *, status: str = "ok", message: str | None = None
    ) -> str:
        return self.span(
            parent,
            "tool",
            f"tool:{name}",
            status=status,
            status_message=message,
            attrs={"agentflight.tool.name": name, "agentflight.tool.args": "{}"},
            duration_ms=120,
        )

    def agent(
        self,
        parent: str | None,
        name: str | None,
        *,
        task: str | None = None,
        model: str | None = None,
        launch: str | None = None,
        status: str = "ok",
        message: str | None = None,
        span_id: str | None = None,
        prompt: str | None = None,
        output: str | None = None,
        duration_ms: float = 30_000,
        ended: bool = True,
        extra: dict[str, Any] | None = None,
    ) -> str:
        attrs: dict[str, Any] = {}
        if name is not None:
            attrs["agentflight.agent.name"] = name
            attrs["agentflight.node.name"] = name
        if task is not None:
            attrs["agentflight.agent.task"] = task
        if model is not None:
            attrs["agentflight.agent.model"] = model
        if launch is not None:
            attrs["agentflight.agent.launch_span_id"] = launch
        if prompt is not None:
            attrs["agentflight.node.input"] = prompt
        if output is not None:
            attrs["agentflight.node.output"] = output
        attrs.update(extra or {})
        return self.span(
            parent,
            "node",
            f"agent:{name}",
            status=status,
            status_message=message,
            attrs=attrs,
            duration_ms=duration_ms,
            span_id=span_id,
            ended=ended,
        )


def ten_agent_run(run_id: str, child_run_id: str) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """A Claude-Code-like run with 10 agents: hook-shaped (agent nodes under the root,
    linked by launch_span_id) and SDK-shaped (nested) agents, a failing agent, cached
    tokens, a group of spans whose agent node hasn't arrived, a dangling launch id, and a
    linked child run. Returns (spans, names -> span ids)."""
    b = Builder(run_id)
    ids: dict[str, str] = {}
    root = b.run("refactor-auth · Claude Code session", ended=False)
    ids["root"] = root
    b.llm(root, 61_200, 1_850, cache_read=58_000, cache_write=2_400)
    b.llm(root, 74_900, 2_210, cache_read=71_500, cache_write=1_100)

    def worker(
        name: str,
        task: str | None,
        launch_parent: str,
        *,
        llm: int,
        tools: int,
        scale: int,
        model: str | None = "claude-sonnet-4",
        status: str = "ok",
        message: str | None = None,
        nested_parent: str | None = None,
    ) -> str:
        launch = b.tool(launch_parent, "Agent")
        parent = nested_parent if nested_parent else root
        agent = b.agent(
            parent,
            name,
            task=task,
            model=model,
            launch=None if nested_parent else launch,
            status=status,
            message=message,
            prompt=f"You are the {name} agent. {task or ''}",
            output=f"{name}: done." if status == "ok" else None,
        )
        for i in range(llm):
            b.llm(
                agent,
                scale * (i + 2),
                scale // 20,
                cache_read=scale * (i + 2) - scale // 2,
                cache_write=scale // 10,
            )
        for i in range(tools):
            failing = status == "error" and i == tools - 1
            b.tool(
                agent,
                "Bash" if i % 2 else "Read",
                status="error" if failing else "ok",
                message="pytest exited with status 1 (3 failed)" if failing else None,
            )
        ids[name] = agent
        return agent

    worker("Explore", "Map the auth module and its callers", root, llm=4, tools=9, scale=9_000)
    worker("planner", "Draft the session-token migration plan", root, llm=3, tools=2, scale=7_000)
    worker(
        "test-runner",
        "Run the auth test suite",
        root,
        llm=2,
        tools=5,
        scale=6_000,
        status="error",
        message="3 tests failed in tests/test_sessions.py",
    )
    reviewer = worker(
        "code-reviewer", "Review the diff for regressions", root, llm=3, tools=4, scale=8_000
    )
    ids["child_anchor"] = b.tool(reviewer, "Agent")
    impl = worker("implementer", "Implement token rotation", root, llm=4, tools=12, scale=8_000)
    # Hook shape, nested: under the root, launched from an Agent call inside "implementer"
    # (Claude Code names its launching tool "Agent"; older versions "Task"). db-migrator
    # does most of the implementer's work: more own tokens than its parent.
    for name, task, model, calls in (
        ("db-migrator", "Write migration 0007 for session tokens", "claude-haiku-4", 4),
        ("docs-writer", None, None, 1),  # its side files were missing: name only
    ):
        launch = b.tool(impl, "Agent")
        agent = b.agent(root, name, task=task, model=model, launch=launch)
        for i in range(calls):
            tokens = 15_000 if calls == 1 else 52_000 + 6_000 * i
            b.llm(
                agent,
                tokens,
                900,
                cache_read=tokens - 3_000,
                cache_write=600,
                model="claude-haiku-4",
            )
        b.tool(agent, "Edit")
        ids[name] = agent
    audit = worker("security-audit", "Audit token storage", root, llm=2, tools=3, scale=5_000)
    # SDK shape, nested: the agent node sits under a tool span inside its parent agent.
    worker(
        "dependency-scan",
        "Check auth dependencies for CVEs",
        audit,
        llm=1,
        tools=2,
        scale=4_000,
        nested_parent=b.spans[-1]["span_id"],
    )
    # A launch id that names nothing stored: falls back to main.
    agent = b.agent(root, "general-purpose", task=f"Summarise findings {XSS}", launch="f" * 16)
    b.llm(agent, 9_000, 700, cache_read=8_000)
    ids["general-purpose"] = agent
    # An agent still running: its node isn't stored yet, its spans are.
    missing = b.new_id()
    ids["missing"] = missing
    b.llm(missing, 18_000, 400, cache_read=16_500, cache_write=500)
    b.tool(missing, "Grep")
    b.tool(missing, "Read")

    child = Builder(child_run_id, start_ns=1_700_000_100_000_000_000)
    croot = child.run("lint-fix (sub-run)", parent=(run_id, ids["child_anchor"]))
    child.llm(croot, 12_000, 800, cache_read=10_000)
    child.tool(croot, "ruff")
    return b.spans + child.spans, ids
