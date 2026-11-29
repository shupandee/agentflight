"""Measure run diff (agentflight.diff) cost against its three limits, on this machine.

    python scripts/bench_diff.py              # 5 repeats, prints a Markdown report
    python scripts/bench_diff.py --quick      # tiny sizes, 1 repeat, for a smoke check

Method
------
Everything runs in-process on ``diff_runs`` (no server, no database): the inputs are
synthetic run documents shaped like ``GET /v1/runs/{id}`` responses. Each run is a run
span with ``node`` spans, each holding one model call and one tool call; the head run is a
copy of the base run in which every 10th model and tool call has a changed payload.

* **Span count:** runs of N spans with short payloads (the stored characters per run are
  reported with each row).
  Time per diff, and peak Python memory (``tracemalloc``, measured in a separate untimed
  pass because tracing slows the code down). Peak memory counts what the diff allocates,
  not the two input documents, which exist before it starts.
* **Stored payload:** 1,000-span runs whose payloads are padded so each run holds S
  characters of stored payload (``agentflight.diff.stored_size``). Time and peak memory.
* **difflib input:** one changed string pair of L characters in 80-character lines, given
  to the diff's text-diff step (``difflib.unified_diff``) with the input cap disabled.
  Two edit patterns: every 10th line changed, and every line changed.
* **Many large changed strings:** a run whose tool results are 320 multi-line strings of
  about 190,000 characters each (every 10th line changed in the head run), diffed with the
  default caps (per-string ``max_difflib_chars`` and per-diff
  ``max_difflib_total_chars``) and, once, with no difflib caps.

Each timing is the median of ``--repeats`` runs, with the min-max spread. The machine,
Python and package versions and load average are printed; nothing is estimated.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import statistics
import subprocess
import time
import tracemalloc
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any

from agentflight import attributes as A
from agentflight.diff import Change, DiffOptions, _text_diff, diff_runs, stored_size


def sid(n: int) -> str:
    return format(n, "016x")


def make_run(run_id: str, spans: int, pad: int, changed: bool) -> dict[str, Any]:
    """A run of about ``spans`` spans; ``pad`` extra characters per payload value."""
    filler = "x" * pad
    events: list[dict[str, Any]] = [
        {
            "span_id": sid(1),
            "parent_span_id": None,
            "kind": "run",
            "name": "run:bench",
            "status": "ok",
            "status_message": None,
            "start_time_ns": 0,
            "end_time_ns": 10**12,
            "attributes": {A.KIND: "run", A.RUN_NAME: "bench", A.RUN_METADATA: {}},
            "truncated": {},
            "redacted": {},
            "span_events": [],
        }
    ]
    n = 2
    step = 0
    while n + 2 < spans + 1:
        node = n
        t = n * 1_000
        events.append(_event(node, 1, "node", f"node:step{step}", t, {A.NODE_NAME: f"step{step}"}))
        edit = changed and step % 10 == 0
        events.append(
            _event(
                node + 1,
                node,
                "llm",
                "llm:m1",
                t + 10,
                {
                    A.LLM_MODEL: "m1",
                    A.LLM_MESSAGES: json.dumps(
                        [{"role": "user", "content": f"question {step} {filler}"}]
                    ),
                    A.LLM_RESPONSE: f"answer {step}{' edited' if edit else ''} {filler}",
                    A.LLM_TOKENS_IN: 40,
                    A.LLM_TOKENS_OUT: 20,
                },
            )
        )
        events.append(
            _event(
                node + 2,
                node,
                "tool",
                "tool:search",
                t + 20,
                {
                    A.TOOL_NAME: "search",
                    A.TOOL_ARGS: json.dumps({"q": f"query {step}", "pad": filler}),
                    A.TOOL_RESULT: f"result {step}{' edited' if edit else ''} {filler}",
                },
            )
        )
        n += 3
        step += 1
    return {
        "id": run_id,
        "name": "bench",
        "status": "ok",
        "root_span_id": sid(1),
        "start_time_ns": 0,
        "end_time_ns": 10**12,
        "duration_ms": 1e6,
        "metadata": {},
        "event_count": len(events),
        "dropped_spans": 0,
        "events": events,
        "events_limit": None,
    }


def _event(
    n: int, parent: int, kind: str, name: str, start: int, attrs: dict[str, Any]
) -> dict[str, Any]:
    return {
        "span_id": sid(n),
        "parent_span_id": sid(parent),
        "kind": kind,
        "name": name,
        "status": "ok",
        "status_message": None,
        "start_time_ns": start,
        "end_time_ns": start + 5,
        "attributes": {A.KIND: kind, **attrs},
        "truncated": {},
        "redacted": {},
        "span_events": [],
    }


def timed(fn: Callable[[], Any], repeats: int) -> list[float]:
    out = []
    for _ in range(repeats):
        t0 = time.perf_counter_ns()
        fn()
        out.append((time.perf_counter_ns() - t0) / 1e6)
    return out


def peak_mib(fn: Callable[[], Any]) -> float:
    tracemalloc.start()
    try:
        fn()
        return tracemalloc.get_traced_memory()[1] / 2**20
    finally:
        tracemalloc.stop()


def machine_info() -> list[str]:
    cpu = platform.processor() or platform.machine()
    with contextlib.suppress(OSError):
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu = line.split(":", 1)[1].strip()
                break
    virt = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        out = subprocess.run(["lscpu"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if line.startswith("Hypervisor vendor:"):
                virt = f", VM ({line.split(':', 1)[1].strip()})"
    load = ""
    with contextlib.suppress(OSError):
        load = f"{os.getloadavg()[0]:.2f}"
    return [
        f"- Machine: {platform.system()} {platform.release()} ({platform.machine()}), {cpu}, "
        f"{os.cpu_count()} CPUs{virt}",
        f"- Python: {platform.python_implementation()} {platform.python_version()}",
        f"- Packages: agentflight {metadata.version('agentflight-sdk')}",
        f"- Load average (1 min) at start: {load}",
    ]


def _row(values: list[float]) -> tuple[str, str]:
    med = statistics.median(values)
    return f"{med:,.1f} ms", f"{min(values):,.1f} to {max(values):,.1f} ms"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    repeats = 1 if args.quick else args.repeats
    span_sizes = [100, 300] if args.quick else [1_000, 5_000, 10_000, 20_000, 50_000]
    char_sizes = [2**20] if args.quick else [2**20, 16 * 2**20, 64 * 2**20, 128 * 2**20]
    text_sizes = [10_000] if args.quick else [50_000, 200_000, 500_000, 1_000_000, 2_000_000]
    unlimited = DiffOptions(
        max_spans=10**9,
        max_chars=10**12,
        max_difflib_chars=10**12,
        max_difflib_total_chars=10**12,
    )
    data: dict[str, Any] = {
        "repeats": repeats,
        "spans": [],
        "chars": [],
        "difflib": [],
        "budget": [],
    }
    info = machine_info()

    for n in span_sizes:
        base, head = make_run("b" * 32, n, 0, False), make_run("c" * 32, n, 0, True)
        times = timed(lambda b=base, h=head: diff_runs(b, h, unlimited), repeats)
        mem = peak_mib(lambda b=base, h=head: diff_runs(b, h, unlimited))
        data["spans"].append(
            {
                "spans": base["event_count"],
                "stored_chars": stored_size(base),
                "ms": times,
                "peak_mib": mem,
            }
        )

    for target in char_sizes:
        probe = make_run("b" * 32, 1_000, 0, False)
        per_value = 5 * (len(probe["events"]) - 1) // 3  # padded values per run
        pad = max(0, (target - stored_size(probe)) // max(per_value, 1))
        base, head = make_run("b" * 32, 1_000, pad, False), make_run("c" * 32, 1_000, pad, True)
        times = timed(lambda b=base, h=head: diff_runs(b, h, unlimited), repeats)
        mem = peak_mib(lambda b=base, h=head: diff_runs(b, h, unlimited))
        data["chars"].append(
            {
                "spans": base["event_count"],
                "stored_chars": stored_size(base),
                "ms": times,
                "peak_mib": mem,
            }
        )

    for pattern, every in (("every 10th line changed", 10), ("every line changed", 1)):
        for size in text_sizes:
            lines = [f"{i:08d} " + "y" * 70 for i in range(size // 80)]
            other = [ln + " z" if i % every == 0 else ln for i, ln in enumerate(lines)]
            a, b = "\n".join(lines), "\n".join(other)

            def run_text(a: str = a, b: str = b) -> None:
                _text_diff(Change("f", "changed", "differs"), a, b, unlimited)

            data["difflib"].append(
                {"pattern": pattern, "chars": len(a), "ms": timed(run_text, repeats)}
            )

    # Whole diffs where many values are large multi-line strings that changed: the cost of
    # the text diffs with the default per-string and per-diff difflib caps, and without.
    value_chars = 190_000 if not args.quick else 5_000  # both sides under the 200k cap
    values = 320 if not args.quick else 4
    lines = [f"{i:08d} " + "y" * 70 for i in range(value_chars // 80)]
    a_text = "\n".join(lines)
    b_text = "\n".join(ln + " z" if i % 10 == 0 else ln for i, ln in enumerate(lines))
    big_base = make_run("b" * 32, 1, 0, False)
    big_head = make_run("c" * 32, 1, 0, False)
    for k in range(values):
        for doc, text in ((big_base, a_text), (big_head, b_text)):
            doc["events"].append(
                _event(
                    k + 2,
                    1,
                    "tool",
                    "tool:read",
                    1_000 * (k + 2),
                    {A.TOOL_NAME: "read", A.TOOL_ARGS: json.dumps({"k": k}), A.TOOL_RESULT: text},
                )
            )
    big_base["event_count"] = big_head["event_count"] = len(big_base["events"])
    defaults = DiffOptions(max_spans=10**9, max_chars=10**12)
    for label, opts, reps in (
        ("default caps", defaults, repeats),
        ("no difflib caps", unlimited, 1),
    ):
        times = timed(lambda o=opts: diff_runs(big_base, big_head, o), reps)
        result = diff_runs(big_base, big_head, opts)
        diffs = sum(1 for p in result.pairs for c in p.changes if c.text_diff is not None)
        data["budget"].append(
            {
                "label": label,
                "values": values,
                "value_chars": len(a_text),
                "stored_chars": stored_size(big_base),
                "text_diffs": diffs,
                "ms": times,
            }
        )

    print("## Run diff cost against its limits (one machine)\n")
    print("\n".join(info))
    print(f"- {repeats} repeat(s) per row; the median and min-max spread are shown\n")
    print("### Span count (short payloads, every 10th call changed)\n")
    print("| Spans per run | Stored chars per run | Median per diff | Spread | Peak memory |")
    print("| ---: | ---: | ---: | ---: | ---: |")
    for r in data["spans"]:
        med, spread = _row(r["ms"])
        print(
            f"| {r['spans']:,} | {r['stored_chars']:,} | {med} | {spread} "
            f"| {r['peak_mib']:,.1f} MiB |"
        )
    print("\n### Stored payload (1,000-span runs, every 10th call changed)\n")
    print("| Stored chars per run | Median per diff | Spread | Peak memory |")
    print("| ---: | ---: | ---: | ---: |")
    for r in data["chars"]:
        med, spread = _row(r["ms"])
        print(f"| {r['stored_chars']:,} | {med} | {spread} | {r['peak_mib']:,.1f} MiB |")
    print("\n### difflib input (one changed string pair, 80-character lines)\n")
    print("| Edit pattern | Characters per side | Median | Spread |")
    print("| --- | ---: | ---: | ---: |")
    for r in data["difflib"]:
        med, spread = _row(r["ms"])
        print(f"| {r['pattern']} | {r['chars']:,} | {med} | {spread} |")
    print("\n### Many large changed strings in one diff (every 10th line changed)\n")
    print(
        "| Caps | Changed values | Characters per value | Stored chars per run "
        "| Text diffs made | Median per diff | Spread |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for r in data["budget"]:
        med, spread = _row(r["ms"])
        print(
            f"| {r['label']} | {r['values']:,} | {r['value_chars']:,} | {r['stored_chars']:,} "
            f"| {r['text_diffs']:,} | {med} | {spread} |"
        )
    if args.json:
        data["machine"] = info
        args.json.write_text(json.dumps(data, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
