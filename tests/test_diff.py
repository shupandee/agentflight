"""Run diff (agentflight.diff): span matching, comparisons, redaction rules and limits."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine

import agentflight
from agentflight import attributes as A
from agentflight.diff import DiffOptions, DiffTooLarge, Pair, RunDiff, diff_runs, iter_strings
from tests.test_redaction import CANARY, _app
from tests.test_replay import LIVE, agent, record, stored

RB = "b" * 32  # base run id
RH = "c" * 32  # head run id
RED = "agentflight.redacted"


def sid(n: int) -> str:
    return format(n, "016x")


def ev(
    n: int,
    kind: str,
    name: str,
    *,
    parent: int | None = 1,
    start: int | None = None,
    dur: int = 100,
    status: str = "ok",
    attrs: dict[str, Any] | None = None,
    redacted: dict[str, Any] | None = None,
    truncated: dict[str, Any] | None = None,
    status_message: str | None = None,
    span_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    start = 1_000 * n if start is None else start
    a = {A.KIND: kind, **(attrs or {})}
    return {
        "span_id": sid(n),
        "parent_span_id": None if parent is None else sid(parent),
        "kind": kind,
        "name": name,
        "status": status,
        "status_message": status_message,
        "start_time_ns": start,
        "end_time_ns": start + dur,
        "attributes": a,
        "truncated": truncated or {},
        "redacted": redacted or {},
        "span_events": span_events or [],
    }


def root(**attrs: Any) -> dict[str, Any]:
    return ev(
        1,
        A.RUN,
        "run:agent",
        parent=None,
        start=0,
        dur=10**6,
        attrs={A.RUN_NAME: "agent", A.RUN_METADATA: {}, **attrs},
    )


def llm(n: int, messages: Any, response: Any, *, model: str = "m1", **kw: Any) -> dict[str, Any]:
    attrs = {A.LLM_MODEL: model, A.LLM_MESSAGES: messages, A.LLM_RESPONSE: response}
    attrs.update(kw.pop("attrs", {}))
    return ev(n, A.LLM, kw.pop("name", f"llm:{model}"), attrs=attrs, **kw)


def tool(n: int, name: str, args: Any, result: Any, **kw: Any) -> dict[str, Any]:
    attrs = {A.TOOL_NAME: name, A.TOOL_ARGS: args, A.TOOL_RESULT: result}
    attrs.update(kw.pop("attrs", {}))
    return ev(n, A.TOOL, f"tool:{name}", attrs=attrs, **kw)


def run(run_id: str, events: list[dict[str, Any]], **fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": run_id,
        "name": "agent",
        "status": "ok",
        "root_span_id": sid(1),
        "start_time_ns": 0,
        "end_time_ns": 10**6,
        "duration_ms": 1.0,
        "metadata": {},
        "event_count": len(events),
        "llm_calls": sum(e["kind"] == A.LLM for e in events),
        "tool_calls": sum(e["kind"] == A.TOOL for e in events),
        "errors": 0,
        "error_events": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": None,
        "dropped_spans": 0,
        "events": events,
        "events_offset": 0,
        "events_limit": None,
    }
    out.update(fields)
    return out


def pair_of(result: RunDiff, *, base: int | None = None, head: int | None = None) -> Pair:
    for p in result.pairs:
        if (base is None or p.base_span_id == sid(base)) and (
            head is None or p.head_span_id == sid(head)
        ):
            return p
    raise AssertionError(f"no pair base={base} head={head}: {result.pairs}")


def matched(result: RunDiff) -> set[tuple[str | None, str | None]]:
    return {(p.base_span_id, p.head_span_id) for p in result.pairs}


def change(p: Pair, field: str) -> Any:
    return next(c for c in p.changes if c.field == field)


def base_agent() -> list[dict[str, Any]]:
    return [
        root(),
        llm(2, [{"role": "user", "content": "hi"}], "CALL Delhi"),
        tool(3, "get_weather", {"city": "Delhi"}, "31C"),
        llm(4, [{"role": "user", "content": "RESULT 31C"}], "Final: 31C"),
    ]


# --- matching ---------------------------------------------------------------------------


def test_identical_runs_are_same() -> None:
    result = diff_runs(run(RB, base_agent()), run(RH, base_agent()))
    assert result.status == "same"
    assert result.pairing == "generic"
    assert all(p.status == "same" for p in result.pairs)
    assert len(result.pairs) == 4
    assert pair_of(result, base=1).match == "root"
    assert result.exit_code() == 0


def test_replay_pair_aligns_by_replay_step(recorded: TestClient) -> None:
    recording, _ = record(recorded, "Weather in Delhi?")
    with agentflight.replay(recording):
        replay_id, _ = agent("Weather in Delhi?")
    base, head = stored(recorded, recording.run_id), stored(recorded, replay_id)

    result = diff_runs(base, head)
    assert result.pairing == "replay"
    steps = [p for p in result.pairs if p.match == "replay_step"]
    assert [(p.replay_step, p.replay_source, p.kind) for p in steps] == [
        (0, "cached", "llm"),
        (1, "cached", "tool"),
        (2, "cached", "llm"),
    ]
    # Cached steps made no call and record no usage; usage is informational anyway.
    assert result.status == "same", result.to_dict()
    assert result.info["tokens_in"]["head"] == 0
    assert not result.warnings


def test_fork_pair_marks_override_and_live_steps(recorded: TestClient) -> None:
    recording, _ = record(recorded, "Weather in Delhi?")
    with agentflight.fork(recording, at=1, output="-5C, snow"):
        fork_id, answer = agent("Weather in Delhi?")
    assert answer == "Final: RESULT -5C, snow"
    LIVE.clear()
    result = diff_runs(stored(recorded, recording.run_id), stored(recorded, fork_id))

    assert result.pairing == "fork"
    steps = {p.replay_step: p for p in result.pairs if p.match == "replay_step"}
    assert steps[0].replay_source == "cached" and steps[0].status == "same"
    assert steps[1].replay_source == "override"
    assert change(steps[1], A.TOOL_RESULT).status == "changed"
    assert steps[2].replay_source == "live"
    assert change(steps[2], A.LLM_MESSAGES).status == "changed"
    assert result.status == "different"
    assert not result.warnings


def test_fork_cached_prefix_change_flagged() -> None:
    head = [
        root(**{A.REPLAY_SOURCE_RUN: RB, A.REPLAY_MODE: "fork", A.REPLAY_FORK_STEP: 2}),
        llm(
            2,
            [{"role": "user", "content": "hi"}],
            "CALL Paris",
            attrs={A.REPLAY_STEP: 0, A.REPLAY_SOURCE: "cached"},
        ),
        tool(
            3,
            "get_weather",
            {"city": "Delhi"},
            "31C",
            attrs={A.REPLAY_STEP: 1, A.REPLAY_SOURCE: "cached"},
        ),
    ]
    result = diff_runs(run(RB, base_agent()), run(RH, head))
    assert result.pairing == "fork"
    assert pair_of(result, base=2).status == "changed"
    assert any("step 0 was served from the recording but differs" in w for w in result.warnings)


def test_reversed_replay_pair_reports_in_caller_orientation() -> None:
    replay = [
        root(**{A.REPLAY_SOURCE_RUN: RB, A.REPLAY_MODE: "replay"}),
        llm(
            12,
            [{"role": "user", "content": "hi"}],
            "CALL Delhi",
            attrs={A.REPLAY_STEP: 0, A.REPLAY_SOURCE: "cached"},
        ),
        tool(
            13,
            "get_weather",
            {"city": "Delhi"},
            "31C",
            attrs={A.REPLAY_STEP: 1, A.REPLAY_SOURCE: "cached"},
        ),
        llm(
            14,
            [{"role": "user", "content": "RESULT 31C"}],
            "Final: 31C",
            attrs={A.REPLAY_STEP: 2, A.REPLAY_SOURCE: "cached"},
        ),
    ]
    # base is the replay, head the original recording
    result = diff_runs(run(RH, replay), run(RB, base_agent()))
    assert result.pairing == "replay"
    assert {(sid(12), sid(2)), (sid(13), sid(3)), (sid(14), sid(4))} <= matched(result)
    p = pair_of(result, base=12)
    assert (p.base_span_id, p.head_span_id, p.replay_step) == (sid(12), sid(2), 0)
    assert result.status == "same"


def test_model_change_matches_llm_span_and_reports_model() -> None:
    head = base_agent()
    head[1] = llm(2, [{"role": "user", "content": "hi"}], "CALL Delhi", model="m2")
    result = diff_runs(run(RB, base_agent()), run(RH, head))
    p = pair_of(result, base=2, head=2)
    assert p.status == "changed"
    assert [c.field for c in p.changes] == [A.LLM_MODEL]  # not also "name"
    assert (change(p, A.LLM_MODEL).base, change(p, A.LLM_MODEL).head) == ("m1", "m2")


def test_inserted_tool_call_does_not_shift_later_matches() -> None:
    base = [root(), llm(2, "a", "x"), tool(3, "fetch", {"u": 1}, "r"), llm(4, "b", "y")]
    head = [
        root(),
        llm(2, "a", "x"),
        tool(3, "lookup", {"q": 1}, "s"),
        tool(5, "parse", {"t": 1}, "v", start=3_500),
        llm(4, "b", "y"),
    ]
    result = diff_runs(run(RB, base), run(RH, head))
    assert pair_of(result, base=4).head_span_id == sid(4)
    assert pair_of(result, base=4).status == "same"
    assert pair_of(result, base=3).match == "lcs"
    assert pair_of(result, base=3).head_span_id == sid(3)
    assert pair_of(result, head=5).status == "added"


def test_same_name_tool_inserted_before_existing_matches_by_input() -> None:
    base = [root(), tool(2, "search", {"q": "a"}, "ra")]
    head = [
        root(),
        tool(3, "search", {"q": "b"}, "rb", start=1_500),
        tool(4, "search", {"q": "a"}, "ra", start=2_500),
    ]
    result = diff_runs(run(RB, base), run(RH, head))
    p = pair_of(result, base=2)
    assert (p.head_span_id, p.match, p.status) == (sid(4), "input", "same")
    added = pair_of(result, head=3)
    assert (added.base_span_id, added.status) == (None, "added")
    # head order is kept: the inserted call is listed before the matched one
    order = [(x.base_span_id, x.head_span_id) for x in result.pairs]
    assert order.index((None, sid(3))) < order.index((sid(2), sid(4)))


def test_redacted_input_never_matches_in_input_pass() -> None:
    marker = {A.TOOL_ARGS: {"rules": ["keys"], "count": 1}}
    base = [root(), tool(2, "search", '{"q": "[REDACTED:keys]"}', "r", redacted=marker)]
    head = [
        root(),
        tool(3, "search", {"q": "other"}, "x", start=1_500),
        tool(4, "search", '{"q": "[REDACTED:keys]"}', "r", redacted=marker, start=2_500),
    ]
    result = diff_runs(run(RB, base), run(RH, head))
    p = pair_of(result, base=2)
    # Equal markers aren't equal inputs: pass (a) skips it, (b) pairs by occurrence.
    assert (p.head_span_id, p.match) == (sid(3), "occurrence")


def test_same_key_siblings_matched_by_occurrence() -> None:
    base = [root(), tool(2, "search", {"q": 1}, "a"), tool(3, "search", {"q": 2}, "b")]
    head = [root(), tool(2, "search", {"q": 10}, "a"), tool(3, "search", {"q": 20}, "b")]
    result = diff_runs(run(RB, base), run(RH, head))
    assert {(sid(2), sid(2)), (sid(3), sid(3))} <= matched(result)
    assert {pair_of(result, base=n).match for n in (2, 3)} == {"occurrence"}
    assert change(pair_of(result, base=2), A.TOOL_ARGS).paths == ["$.q"]


def test_unmatched_subtree_reported_once_as_added_or_removed() -> None:
    base = [
        root(),
        ev(2, A.NODE, "node:plan", attrs={A.NODE_NAME: "plan"}),
        tool(3, "a", {}, "1", parent=2),
        tool(4, "b", {}, "2", parent=2),
    ]
    head = [root()]
    result = diff_runs(run(RB, base), run(RH, head))
    removed = [p for p in result.pairs if p.status == "removed"]
    assert len(removed) == 1
    assert (removed[0].base_span_id, removed[0].subtree_size) == (sid(2), 3)
    back = diff_runs(run(RH, head), run(RB, base))
    assert [(p.head_span_id, p.status) for p in back.pairs if p.status == "added"] == [
        (sid(2), "added")
    ]


def test_orphan_and_cycle_spans_are_aligned_under_virtual_root() -> None:
    def events() -> list[dict[str, Any]]:
        return [
            root(),
            tool(2, "orphan", {}, "o", parent=99),  # parent not in the run
            ev(3, "span", "loop-a", parent=4),  # 3 <-> 4: a parent cycle
            ev(4, "span", "loop-b", parent=3),
        ]

    result = diff_runs(run(RB, events()), run(RH, events()))
    assert result.status == "same"
    assert {(sid(n), sid(n)) for n in (1, 2, 3, 4)} <= matched(result)


def test_timing_only_difference_is_same_with_timing_delta() -> None:
    head = base_agent()
    head[2] = tool(3, "get_weather", {"city": "Delhi"}, "31C", dur=600, start=3_200)
    result = diff_runs(run(RB, base_agent()), run(RH, head, duration_ms=2.5))
    p = pair_of(result, base=3)
    assert p.status == "same"
    assert p.duration_delta_ms == pytest.approx(0.0005)
    assert p.start_offset_delta_ms == pytest.approx(0.0002)
    assert result.status == "same"
    assert result.info["duration_ms"]["delta"] == pytest.approx(1.5)


def test_token_cost_and_status_deltas() -> None:
    usage = {A.LLM_TOKENS_IN: 10, A.LLM_TOKENS_OUT: 5, A.LLM_COST_USD: 0.01}
    base = [root(), llm(2, "q", "a", attrs=usage)]
    head = [root(), llm(2, "q", "a", attrs={**usage, A.LLM_TOKENS_IN: 12}, status="error")]
    result = diff_runs(run(RB, base, tokens_in=10), run(RH, head, tokens_in=12, status="error"))
    p = pair_of(result, base=2)
    assert [c.field for c in p.changes] == ["status"]  # usage isn't a change
    assert p.usage == {"tokens_in": {"base": 10, "head": 12, "delta": 2}}
    assert result.info["tokens_in"] == {"base": 10, "head": 12, "delta": 2}
    assert result.run == {"status": {"base": "ok", "head": "error"}}
    assert result.status == "different"


def test_token_only_difference_is_same_and_strict_exit_zero() -> None:
    def events(tin: int, tout: int, cost: float) -> list[dict[str, Any]]:
        usage = {A.LLM_TOKENS_IN: tin, A.LLM_TOKENS_OUT: tout, A.LLM_COST_USD: cost}
        return [root(), llm(2, [{"role": "user", "content": "q"}], "a", attrs=usage)]

    result = diff_runs(
        run(RB, events(10, 5, 0.01), tokens_in=10, tokens_out=5, cost_usd=0.01),
        run(RH, events(40, 9, 0.05), tokens_in=40, tokens_out=9, cost_usd=0.05),
    )
    p = pair_of(result, base=2)
    assert (p.status, p.changes) == ("same", [])
    assert p.usage["tokens_in"] == {"base": 10, "head": 40, "delta": 30}
    assert set(p.usage) == {"tokens_in", "tokens_out", "cost_usd"}
    assert result.run == {}
    assert set(result.info) == {"tokens_in", "tokens_out", "cost_usd"}
    assert result.status == "same"
    assert result.exit_code(strict=True) == 0


def test_error_type_and_message_change() -> None:
    err = {A.ERROR_TYPE: "LookupError", A.ERROR_MESSAGE: "no data", A.FAILURE_ID: "f1"}
    base = [root(), tool(2, "w", {}, None, status="error", attrs=err, status_message="no data")]
    head = [
        root(),
        tool(
            2,
            "w",
            {},
            None,
            status="error",
            status_message="down",
            attrs={**err, A.ERROR_TYPE: "TimeoutError", A.ERROR_MESSAGE: "down"},
        ),
    ]
    p = pair_of(diff_runs(run(RB, base), run(RH, head)), base=2)
    fields = {c.field for c in p.changes}
    assert fields == {"status_message", A.ERROR_TYPE, A.ERROR_MESSAGE}


def test_payload_change_reports_json_paths() -> None:
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "a\nb\nc"}]
    new = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "a\nB\nc"}]
    base = [root(), llm(2, json.dumps(msgs), "x")]  # stored form: a JSON string
    head = [root(), llm(2, new, "x")]  # API form: parsed
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), A.LLM_MESSAGES)
    assert c.paths == ["$[1].content"]
    assert c.text_diff is not None and "-b" in c.text_diff and "+B" in c.text_diff


def test_payload_diff_is_capped() -> None:
    a = {f"k{i}": i for i in range(30)}
    b = {f"k{i}": i + 1 for i in range(30)}
    base = [root(), tool(2, "t", a, "\n".join(map(str, range(100))))]
    head = [root(), tool(2, "t", b, "\n".join(str(i + 1000) for i in range(100)))]
    opts = DiffOptions(max_paths=5, max_diff_lines=10)
    p = pair_of(diff_runs(run(RB, base), run(RH, head), opts), base=2)
    args, res = change(p, A.TOOL_ARGS), change(p, A.TOOL_RESULT)
    assert len(args.paths) == 5 and args.paths_truncated
    assert res.text_diff is not None and len(res.text_diff) == 10 and res.text_diff_truncated


def test_difflib_input_cap_skips_text_diff_but_reports_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agentflight.diff as d

    calls: list[int] = []
    real = d.difflib.unified_diff

    def spy(a: Any, b: Any, *args: Any, **kw: Any) -> Any:
        calls.append(len(a))
        return real(a, b, *args, **kw)

    monkeypatch.setattr(d.difflib, "unified_diff", spy)
    base = [root(), tool(2, "t", {}, "x" * 5_000)]
    head = [root(), tool(2, "t", {}, "y" * 5_000)]
    p = pair_of(
        diff_runs(run(RB, base), run(RH, head), DiffOptions(max_difflib_chars=1_000)), base=2
    )
    c = change(p, A.TOOL_RESULT)
    assert (c.status, c.too_large_for_text_diff, c.text_diff) == ("changed", True, None)
    assert calls == []  # difflib never saw the oversized strings


def test_difflib_total_budget_skips_later_text_diffs() -> None:
    base = [root()] + [tool(n, "t", {}, f"{n}\n" + "a" * 600) for n in range(2, 7)]
    head = [root()] + [tool(n, "t", {}, f"{n}\n" + "b" * 600) for n in range(2, 7)]
    opts = DiffOptions(max_difflib_chars=1_000, max_difflib_total_chars=2_500)
    result = diff_runs(run(RB, base), run(RH, head), opts)
    results = [change(pair_of(result, base=n), A.TOOL_RESULT) for n in range(2, 7)]
    # each pair is about 1,208 characters: two fit in 2,500, the rest are skipped
    assert [c.text_diff is not None for c in results] == [True, True, False, False, False]
    assert all(c.status == "changed" for c in results)
    assert [c.too_large_for_text_diff for c in results] == [False, False, True, True, True]
    # the budget is per call
    again = diff_runs(run(RB, base), run(RH, head), opts)
    assert change(pair_of(again, base=2), A.TOOL_RESULT).text_diff is not None


def test_span_cap_raises_diff_too_large() -> None:
    events = [root()] + [tool(n, "t", {}, "r") for n in range(2, 12)]
    with pytest.raises(DiffTooLarge, match="head run has 11 spans; the diff limit is 10"):
        diff_runs(run(RB, base_agent()), run(RH, events), DiffOptions(max_spans=10))
    # event_count counts too, so a paged document can't slip under the limit
    with pytest.raises(DiffTooLarge, match="base run has 50 spans"):
        diff_runs(
            run(RB, base_agent(), event_count=50), run(RH, base_agent()), DiffOptions(max_spans=10)
        )


def test_char_cap_raises_diff_too_large() -> None:
    big = [root(), tool(2, "t", {}, "x" * 10_000)]
    with pytest.raises(DiffTooLarge, match=r"base run holds \d+ characters of stored payload"):
        diff_runs(run(RB, big), run(RH, base_agent()), DiffOptions(max_chars=5_000))
    diff_runs(run(RB, big), run(RH, base_agent()), DiffOptions(max_chars=50_000))


# --- redaction and truncation -----------------------------------------------------------


def test_redacted_both_sides_is_unknown_not_same() -> None:
    info = {A.TOOL_RESULT: {"rules": ["openai"], "count": 1}}
    base = [root(), tool(2, "t", {}, "[REDACTED:openai]", redacted=info)]
    head = [root(), tool(2, "t", {}, "[REDACTED:openai]", redacted=info)]
    result = diff_runs(run(RB, base), run(RH, head))
    c = change(pair_of(result, base=2), A.TOOL_RESULT)
    assert (c.status, c.reason, c.base, c.head) == ("unknown", "redacted on both", None, None)
    assert pair_of(result, base=2).status == "unknown"


def test_redaction_rule_difference_is_reported_from_map_only() -> None:
    base = [
        root(),
        tool(
            2, "t", {}, "[REDACTED:keys]", redacted={A.TOOL_RESULT: {"rules": ["keys"], "count": 1}}
        ),
    ]
    head = [
        root(),
        tool(
            2, "t", {}, "[REDACTED:keys]", redacted={A.TOOL_RESULT: {"rules": ["keys"], "count": 2}}
        ),
    ]
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), A.TOOL_RESULT)
    assert (c.status, c.reason) == ("changed", "redaction differs")
    assert (c.base, c.head, c.paths, c.text_diff) == (None, None, [], None)
    assert c.redaction == {
        "base": {"rules": ["keys"], "count": 1},
        "head": {"rules": ["keys"], "count": 2},
    }


def test_redacted_one_side_withholds_both_values() -> None:
    base = [
        root(),
        tool(
            2,
            "t",
            {},
            "[REDACTED:openai]",
            redacted={A.TOOL_RESULT: {"rules": ["openai"], "count": 1}},
        ),
    ]
    head = [root(), tool(2, "t", {}, "plain value")]
    result = diff_runs(run(RB, base), run(RH, head))
    c = change(pair_of(result, base=2), A.TOOL_RESULT)
    assert (c.status, c.reason) == ("unknown", "redacted on base")
    assert (c.base, c.head, c.text_diff) == (None, None, None)  # plain side not shown next to it
    assert "plain value" not in json.dumps(result.to_dict()["pairs"][1]["changes"])


def test_partially_masked_string_equal_is_unknown() -> None:
    info = {A.TOOL_RESULT: {"rules": ["internal"], "count": 1}}
    text = "token [REDACTED:internal] ok"
    base = [root(), tool(2, "t", {}, text, redacted=info)]
    head = [root(), tool(2, "t", {}, text, redacted=info)]
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), A.TOOL_RESULT)
    assert (c.status, c.reason) == ("unknown", "redacted on both")
    head2 = [root(), tool(2, "t", {}, "token [REDACTED:internal] failed", redacted=info)]
    c2 = change(pair_of(diff_runs(run(RB, base), run(RH, head2)), base=2), A.TOOL_RESULT)
    assert (c2.status, c2.reason) == ("changed", "differs outside redacted parts")
    assert (c2.paths, c2.base, c2.head, c2.text_diff) == (["$"], None, None, None)


def test_redaction_failed_and_dropped_treated_as_redacted() -> None:
    failed = {A.TOOL_RESULT: {"rules": ["<error>"], "count": 1}}
    base = [root(), tool(2, "t", {}, "[REDACTION_FAILED]", redacted=failed)]
    head = [root(), tool(2, "t", {}, "[REDACTION_FAILED]", redacted=failed)]
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), A.TOOL_RESULT)
    assert c.status == "unknown"

    dropped = {"customer.ssn": {"rules": ["ssn"], "count": 1, "dropped": True}}
    base = [root(), tool(2, "t", {}, "r", redacted=dropped)]  # attribute gone, map remains
    head = [root(), tool(2, "t", {}, "r", redacted=dropped)]
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), "customer.ssn")
    assert (c.status, c.reason) == ("unknown", "redacted on both")


def test_truncated_equal_prefix_is_unknown() -> None:
    trunc = {A.TOOL_RESULT: {"original_length": 900, "stored_length": 10, "reason": "max"}}
    base = [root(), tool(2, "t", {}, "aaaaaaaaaa", truncated=trunc)]
    head = [root(), tool(2, "t", {}, "aaaaaaaaaa", truncated=trunc)]
    c = change(pair_of(diff_runs(run(RB, base), run(RH, head)), base=2), A.TOOL_RESULT)
    assert (c.status, c.reason) == ("unknown", "truncated on both")
    head2 = [root(), tool(2, "t", {}, "aaaaabbbbb", truncated=trunc)]
    c2 = change(pair_of(diff_runs(run(RB, base), run(RH, head2)), base=2), A.TOOL_RESULT)
    assert c2.status == "changed"


def test_run_level_same_not_claimed_when_any_unknown() -> None:
    info = {A.TOOL_RESULT: {"rules": ["openai"], "count": 1}}
    base = [root(), tool(2, "t", {}, "[REDACTED:openai]", redacted=info)]
    result = diff_runs(run(RB, base), run(RH, [dict(e) for e in base]))
    assert result.status == "not_comparable"
    assert result.counts()["unknown"] == 1


def test_run_diff_exit_codes_and_strict() -> None:
    info = {A.TOOL_RESULT: {"rules": ["openai"], "count": 1}}
    redacted = [root(), tool(2, "t", {}, "[REDACTED:openai]", redacted=info)]
    unknown = diff_runs(run(RB, redacted), run(RH, redacted))
    assert (unknown.exit_code(), unknown.exit_code(strict=True)) == (3, 1)
    head = base_agent()
    head[2] = tool(3, "get_weather", {"city": "Paris"}, "18C")
    assert diff_runs(run(RB, base_agent()), run(RH, head)).exit_code() == 1
    assert diff_runs(run(RB, base_agent()), run(RH, base_agent())).exit_code(strict=True) == 0


def test_incomplete_recording_warns() -> None:
    result = diff_runs(
        run(RB, base_agent(), dropped_spans=3),
        run(RH, base_agent()[:2], event_count=4, events_limit=2),
    )
    assert any(
        "base run is an incomplete recording (3 spans dropped)" in w for w in result.warnings
    )
    assert any("head document holds 2 of 4 spans" in w for w in result.warnings)


# --- nothing new is revealed ------------------------------------------------------------


@pytest.fixture
def policy_api(engine: Engine, tmp_path: Path) -> Iterator[TestClient]:
    with _app(engine, tmp_path) as c:
        yield c


def _span(trace: str, n: int, attrs: dict[str, Any], parent: int | None = 1) -> dict[str, Any]:
    return {
        "trace_id": trace,
        "span_id": sid(n),
        "parent_span_id": None if parent is None else sid(parent),
        "name": attrs.get(A.TOOL_NAME, "run:agent"),
        "start_time_ns": 1_000 * n,
        "end_time_ns": 1_000 * n + 500,
        "status": "ok",
        "attributes": attrs,
    }


def test_diff_output_never_contains_text_absent_from_both_runs(policy_api: TestClient) -> None:
    secrets = {RB: (CANARY, "secret-alpha"), RH: ("sk-other0123456789abcdefOTHER", "secret-beta")}
    for trace, (key, internal) in secrets.items():
        spans = [
            _span(
                trace,
                1,
                {A.KIND: A.RUN, A.RUN_NAME: "agent", A.RUN_METADATA: json.dumps({"api_key": key})},
                parent=None,
            ),
            _span(
                trace,
                2,
                {
                    A.KIND: A.TOOL,
                    A.TOOL_NAME: "call",
                    A.TOOL_ARGS: json.dumps({"auth": f"Bearer {key}", "q": trace[:4]}),
                    A.TOOL_RESULT: f"ok {internal} done",
                },
            ),
            _span(
                trace,
                3,
                {
                    A.KIND: A.TOOL,
                    A.TOOL_NAME: "plain",
                    A.TOOL_ARGS: json.dumps({"q": trace[:4]}),
                    A.TOOL_RESULT: f"line1\n{trace[:6]}\nline3",
                },
            ),
        ]
        resp = policy_api.post("/v1/spans", json={"spans": spans})
        assert resp.status_code == 202 and resp.json()["rejected"] == 0
    base = policy_api.get(f"/v1/runs/{RB}").json()
    head = policy_api.get(f"/v1/runs/{RH}").json()
    result = diff_runs(base, head).to_dict()
    text = json.dumps(result)
    for key, internal in secrets.values():
        assert key not in text and internal not in text

    corpus = json.dumps(base) + json.dumps(head)
    corpus_raw = corpus.encode().decode("unicode_escape")
    for p in result["pairs"]:
        for c in p["changes"]:
            values = [c["base"], c["head"], *(line[1:] for line in c["text_diff"] or [])]
            for s in iter_strings(values):
                if s.startswith("@") or not s:
                    continue  # hunk headers and blank context
                assert s in corpus or s in corpus_raw, s
    assert result["status"] == "different"
