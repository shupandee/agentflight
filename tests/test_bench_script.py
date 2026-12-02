"""The overhead benchmark script runs end to end (a few runs only) and reports real counts."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_overhead_benchmark_runs(tmp_path: Path) -> None:
    out = tmp_path / "bench.json"
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/bench_overhead.py",
            *("--repeats", "1", "--runs", "4", "--warmup", "1", "--sync-runs", "2"),
            *("--ingest-batches", "1", "--json", str(out)),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "| Payload | Scenario |" in proc.stdout and "Python: CPython" in proc.stdout
    data = json.loads(out.read_text())
    assert data["repeats"] == 1 and data["runs"] == 4 and data["spans_per_run"] == 11
    http = [r for r in data["rows"] if "HTTP" in r["scenario"]]
    assert len(http) == 6
    # A handful of runs can't fill the queue: everything sent is stored, nothing dropped.
    assert all(r["spans_stored"] == r["spans_sent"] and r["sdk_dropped"] == 0 for r in http)
    assert all(r["runs_closed"] == r["runs_sent"] > 0 for r in http)
    assert all(v["median_spans_per_s"] > 0 for v in data["ingest"].values())
    assert "spans/s" in proc.stdout


def test_diff_benchmark_runs(tmp_path: Path) -> None:
    out = tmp_path / "diff.json"
    proc = subprocess.run(
        [sys.executable, "scripts/bench_diff.py", "--quick", "--json", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "(one machine)" in proc.stdout and "Python: CPython" in proc.stdout
    data = json.loads(out.read_text())
    assert data["repeats"] == 1
    assert all(r["ms"][0] > 0 and r["spans"] > 0 for r in data["spans"] + data["chars"])
    assert {r["pattern"] for r in data["difflib"]} == {
        "every 10th line changed",
        "every line changed",
    }


def test_diff_memory_benchmark_runs(tmp_path: Path) -> None:
    out = tmp_path / "memory.json"
    proc = subprocess.run(
        [sys.executable, "scripts/bench_diff_memory.py", "--quick", "--json", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "(one machine)" in proc.stdout and "Python: CPython" in proc.stdout
    data = json.loads(out.read_text())
    (row,) = data["rows"]
    assert row["backend"] == "SQLite" and row["spans"] == 51
    assert row["sql_chars"] >= row["stored_chars"] > 0
    (sample,) = row["samples"]
    assert sample["status"] == "different" and sample["peak_add_mib"] >= 0
    assert sample["response_bytes"] > 0


def test_diff_ingest_benchmark_runs(tmp_path: Path) -> None:
    out = tmp_path / "ingest.json"
    proc = subprocess.run(
        [sys.executable, "scripts/bench_diff_ingest.py", "--quick", "--json", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "(one machine)" in proc.stdout and "worker processes" in proc.stdout
    (row,) = json.loads(out.read_text())["rows"]
    assert len(row["baseline_ms"]) == len(row["under_diff_ms"]) == 20
    assert len(row["diff_ms"]) >= 2 and set(row["diff_codes"]) == {200}
    assert len(row["self_diff_ms"]) == 5


def test_ingest_concurrency_benchmark_runs(tmp_path: Path) -> None:
    out = tmp_path / "concurrency.json"
    proc = subprocess.run(
        [sys.executable, "scripts/bench_ingest_concurrency.py", "--quick", "--json", str(out)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert "(one machine)" in proc.stdout and "8 clients, same run" in proc.stdout
    (row,) = json.loads(out.read_text())["rows"]
    (run,) = row["runs"]
    assert [p["requests"] for p in run["phases"]] == [40, 40, 40]
    assert all(p["codes"] == {"202": 40} for p in run["phases"])
    assert run["phases"][2]["runs_with_wrong_event_count"] == 0
