"""The ``agentflight`` command (client side).

    agentflight diff BASE HEAD [--endpoint URL] [--api-key KEY] [--json] [--no-payloads]
                               [--strict]

BASE and HEAD are run ids on an AgentFlight server or run documents saved with
``Recording.save`` (or ``GET /v1/runs/{id}``). Two run ids are compared by the server
(``GET /v1/runs/{a}/diff/{b}``, read permission, the server's diff limits); when either is a
file, both runs are loaded here and compared with the library's limits.

Exit status: 0 same, 1 different, 3 nothing differs but some values couldn't be compared
(redacted or truncated; 1 with ``--strict``), 2 on errors (a run that can't be loaded, a
run over a diff limit, a busy server, a bad file).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx

from agentflight.diff import DiffOptions, DiffTooLarge, diff_runs

DEFAULT_ENDPOINT = "http://localhost:8000"
_RUN_ID = re.compile(r"[0-9a-f]{32}")
EXIT_ERROR = 2


class CliError(Exception):
    pass


def _headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _http_error(resp: httpx.Response, what: str) -> CliError:
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    if resp.status_code in (401, 403):
        return CliError(f"{what}: not authorized (HTTP {resp.status_code}); check the API key")
    if resp.status_code == 429:
        after = resp.headers.get("Retry-After", "a few")
        return CliError(f"{what}: server busy with other diffs; retry in {after} seconds")
    return CliError(f"{what}: HTTP {resp.status_code}" + (f": {detail}" if detail else ""))


def _client(endpoint: str, api_key: str | None) -> httpx.Client:
    return httpx.Client(base_url=endpoint.rstrip("/"), headers=_headers(api_key), timeout=120.0)


def _is_file(arg: str) -> bool:
    return not _RUN_ID.fullmatch(arg) or Path(arg).is_file()


def _load_file(arg: str) -> dict[str, Any]:
    try:
        doc = json.loads(Path(arg).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CliError(f"{arg}: no such file, and not a run id (32 hex characters)") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CliError(f"{arg}: not a readable run document: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("events"), list) or "id" not in doc:
        raise CliError(f"{arg}: not a run document (expected the JSON of GET /v1/runs/{{id}})")
    return doc


def _fetch_run(client: httpx.Client, run_id: str) -> dict[str, Any]:
    resp = client.get(f"/v1/runs/{run_id}")
    if resp.status_code != 200:
        raise _http_error(resp, f"run {run_id}")
    doc: dict[str, Any] = resp.json()
    return doc


def compare(
    base: str,
    head: str,
    *,
    endpoint: str,
    api_key: str | None,
    payload_diffs: bool = True,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """The diff document (``RunDiff.to_dict()``) for two run ids and/or saved runs."""
    own = client is None
    http = client or _client(endpoint, api_key)
    try:
        if not _is_file(base) and not _is_file(head):
            resp = http.get(
                f"/v1/runs/{base}/diff/{head}",
                params={"payload_diffs": str(payload_diffs).lower()},
            )
            if resp.status_code != 200:
                raise _http_error(resp, "diff")
            result: dict[str, Any] = resp.json()
            return result
        docs = [_load_file(a) if _is_file(a) else _fetch_run(http, a) for a in (base, head)]
    except httpx.HTTPError as exc:
        raise CliError(f"can't reach {endpoint}: {exc}") from exc
    except ValueError as exc:  # a response that isn't JSON
        raise CliError(f"unexpected response from {endpoint}: {exc}") from exc
    finally:
        if own:
            http.close()
    try:
        return diff_runs(docs[0], docs[1], DiffOptions(payload_diffs=payload_diffs)).to_dict()
    except DiffTooLarge as exc:
        raise CliError(str(exc)) from exc


def exit_code(status: str, *, strict: bool) -> int:
    if status == "same":
        return 0
    if status == "different":
        return 1
    if status == "not_comparable":
        return 1 if strict else 3
    raise CliError(f"unexpected diff status {status!r}")


def summary(doc: dict[str, Any]) -> str:
    counts = doc.get("counts") or {}
    status = str(doc.get("status", "")).replace("_", " ")
    parts = [
        f"{counts.get(k, 0)} {k if k != 'unknown' else 'not comparable'}"
        for k in ("changed", "added", "removed", "unknown", "same")
    ]
    lines = [f"{doc.get('base_id')} → {doc.get('head_id')}: {status} ({', '.join(parts)})"]
    for field, v in (doc.get("run") or {}).items():
        lines.append(f"  run {field}: {v.get('base')} → {v.get('head')}")
    for c in doc.get("run_changes") or []:
        lines.append(f"  run {c.get('field')}: {c.get('reason')}")
    for w in doc.get("warnings") or []:
        lines.append(f"  warning: {w}")
    for p in doc.get("pairs") or []:
        if p.get("status") == "same":
            continue
        label = "not comparable" if p.get("status") == "unknown" else p.get("status")
        fields = ", ".join(f"{c.get('field')} ({c.get('reason')})" for c in p.get("changes") or [])
        lines.append(
            f"  {label:<14} {p.get('kind')} {p.get('name')}" + (f": {fields}" if fields else "")
        )
    return "\n".join(lines)


def _diff_command(args: argparse.Namespace) -> int:
    doc = compare(
        args.base,
        args.head,
        endpoint=args.endpoint,
        api_key=args.api_key,
        payload_diffs=not args.no_payloads,
    )
    code = exit_code(str(doc.get("status")), strict=args.strict)
    print(json.dumps(doc, indent=2, ensure_ascii=False) if args.json else summary(doc))
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentflight", description="AgentFlight client")
    sub = parser.add_subparsers(dest="command", required=True)
    d = sub.add_parser(
        "diff",
        help="compare two runs",
        description="Compare two runs (base → head). Exit 0 same, 1 different, 3 not "
        "comparable (1 with --strict), 2 on errors.",
    )
    d.add_argument("base", help="base run: run id, or a saved run JSON file")
    d.add_argument("head", help="head run: run id, or a saved run JSON file")
    d.add_argument(
        "--endpoint",
        default=os.environ.get("AGENTFLIGHT_ENDPOINT", DEFAULT_ENDPOINT),
        help="server URL (env AGENTFLIGHT_ENDPOINT, default %(default)s)",
    )
    d.add_argument(
        "--api-key",
        default=os.environ.get("AGENTFLIGHT_API_KEY"),
        help="API key with read permission (env AGENTFLIGHT_API_KEY)",
    )
    d.add_argument("--json", action="store_true", help="print the full diff as JSON")
    d.add_argument(
        "--no-payloads", action="store_true", help="statuses and JSON paths only, no text diffs"
    )
    d.add_argument(
        "--strict", action="store_true", help="exit 1, not 3, when values couldn't be compared"
    )
    d.set_defaults(func=_diff_command)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        code: int = args.func(args)
    except CliError as exc:
        print(f"agentflight: {exc}", file=sys.stderr)
        return EXIT_ERROR
    return code


if __name__ == "__main__":
    raise SystemExit(main())
