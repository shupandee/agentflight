"""The ``agentflight`` command (client side).

    agentflight diff BASE HEAD [--endpoint URL] [--api-key KEY] [--json] [--no-payloads]
                               [--strict] [--local] [--retries N]

BASE and HEAD are run ids on an AgentFlight server, run documents saved with
``Recording.save`` (or ``GET /v1/runs/{id}``), or exported bundles (``*.afb.jsonl``, from
``agentflight-server export``). Two run ids are compared by the server
(``GET /v1/runs/{a}/diff/{b}``, read permission, the server's diff limits). With
``--local``, or when either argument is a file, the runs are loaded here (run ids with
``GET /v1/runs/{id}``) and compared on this machine with the library's limits. A bundle is
read and checked from disk, with no server or database; one that holds several runs is
addressed as ``bundle.afb.jsonl#RUN_ID``.

A busy server (429) is retried up to ``--retries`` times (default 3), waiting what its
``Retry-After`` says, at most 10 seconds each time.

Exit status: 0 same, 1 different, 3 nothing differs but some values couldn't be compared
(redacted or truncated; 1 with ``--strict``), 2 on errors (a run that can't be loaded, a
run over a diff limit, a server still busy after the retries, a server without the diff
endpoint, a bad file). A limit or a busy server is never exit 1.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from agentflight.bundle_runs import BundleFileError, is_bundle, load_run, split_selector
from agentflight.diff import DEFAULT_MAX_CHARS, DiffOptions, DiffTooLarge, diff_runs

DEFAULT_ENDPOINT = "http://localhost:8000"
_RUN_ID = re.compile(r"[0-9a-f]{32}")
EXIT_ERROR = 2
DEFAULT_RETRIES = 3
MAX_RETRY_WAIT = 10.0  # seconds, whatever Retry-After says
_sleep = time.sleep  # tests replace it


class CliError(Exception):
    pass


def _headers(api_key: str | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"} if api_key else {}


def _detail(resp: httpx.Response) -> str | None:
    try:
        detail = resp.json().get("detail")
    except (ValueError, AttributeError):
        return None
    return detail if isinstance(detail, str) else None


def _local_hint(base: str, head: str) -> str:
    return (
        "to compare them on this machine instead (library limit "
        f"{DEFAULT_MAX_CHARS // (1024 * 1024)} Mi characters per run), run "
        f"`agentflight diff --local {base} {head}`, or save both runs "
        "(GET /v1/runs/{id}, or Recording.save) and run `agentflight diff base.json "
        "head.json`"
    )


def _http_error(resp: httpx.Response, what: str, *, endpoint: str = "") -> CliError:
    detail = _detail(resp)
    if resp.status_code in (401, 403):
        return CliError(f"{what}: not authorized (HTTP {resp.status_code}); check the API key")
    if resp.status_code == 429:
        after = resp.headers.get("Retry-After", "a few")
        return CliError(f"{what}: server still busy with other diffs; retry in {after} seconds")
    if resp.status_code == 404 and detail == "Not Found":
        # FastAPI's answer for a path no route matches; AgentFlight's own 404s say
        # "run not found" (or "base/head run not found").
        return CliError(
            f"{what}: the server at {endpoint or 'the endpoint'} has no route for "
            f"{resp.request.url.path} (HTTP 404 for the path itself, not a missing run); it "
            "is probably older than this client (the run diff endpoint is new after "
            "0.3.0). Upgrade the server, or use --local"
        )
    return CliError(f"{what}: HTTP {resp.status_code}" + (f": {detail}" if detail else ""))


def _client(endpoint: str, api_key: str | None) -> httpx.Client:
    return httpx.Client(base_url=endpoint.rstrip("/"), headers=_headers(api_key), timeout=120.0)


def _get(client: httpx.Client, url: str, retries: int, **kwargs: Any) -> httpx.Response:
    """GET, retrying 429 up to ``retries`` times as ``Retry-After`` says (capped)."""
    for attempt in range(retries + 1):
        resp = client.get(url, **kwargs)
        if resp.status_code != 429 or attempt == retries:
            return resp
        try:
            wait = float(resp.headers.get("Retry-After", "2"))
        except ValueError:
            wait = 2.0
        wait = min(max(wait, 0.0), MAX_RETRY_WAIT)
        print(
            f"agentflight: server busy; retrying in {wait:g} s ({attempt + 1} of {retries})",
            file=sys.stderr,
        )
        _sleep(wait)
    raise AssertionError("unreachable")


def _is_file(arg: str) -> bool:
    return not _RUN_ID.fullmatch(arg) or Path(arg).is_file()


def _load_bundle(path: str, run_id: str | None) -> dict[str, Any]:
    try:
        return load_run(path, run_id)
    except BundleFileError as exc:
        raise CliError(str(exc)) from exc


def _load_file(arg: str) -> dict[str, Any]:
    path, selector = split_selector(arg)
    if is_bundle(path):
        return _load_bundle(path, selector)
    if selector is not None:
        raise CliError(f"{arg}: #RUN_ID picks a run from a bundle (*.afb.jsonl); {path} isn't one")
    try:
        doc = json.loads(Path(arg).read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise CliError(f"{arg}: no such file, and not a run id (32 hex characters)") from exc
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CliError(f"{arg}: not a readable run document: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("events"), list) or "id" not in doc:
        raise CliError(f"{arg}: not a run document (expected the JSON of GET /v1/runs/{{id}})")
    return doc


def _fetch_run(client: httpx.Client, run_id: str, endpoint: str, retries: int) -> dict[str, Any]:
    resp = _get(client, f"/v1/runs/{run_id}", retries)
    if resp.status_code != 200:
        raise _http_error(resp, f"run {run_id}", endpoint=endpoint)
    doc: dict[str, Any] = resp.json()
    return doc


def compare(
    base: str,
    head: str,
    *,
    endpoint: str,
    api_key: str | None,
    payload_diffs: bool = True,
    local: bool = False,
    retries: int = DEFAULT_RETRIES,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """The diff document (``RunDiff.to_dict()``) for two run ids and/or saved runs."""
    own = client is None
    http = client or _client(endpoint, api_key)
    try:
        if not local and not _is_file(base) and not _is_file(head):
            resp = _get(
                http,
                f"/v1/runs/{base}/diff/{head}",
                retries,
                params={"payload_diffs": str(payload_diffs).lower()},
            )
            if resp.status_code == 413:
                raise CliError(
                    f"diff: the server refused (HTTP 413): {_detail(resp)}; "
                    + _local_hint(base, head)
                )
            if resp.status_code != 200:
                raise _http_error(resp, "diff", endpoint=endpoint)
            result: dict[str, Any] = resp.json()
            return result
        docs = [
            _load_file(a) if _is_file(a) else _fetch_run(http, a, endpoint, retries)
            for a in (base, head)
        ]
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
        raise CliError(f"{exc} (this machine's library limit)") from exc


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
        local=args.local,
        retries=args.retries,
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
    d.add_argument(
        "base",
        help="base run: run id, a saved run JSON file, or an exported bundle "
        "(*.afb.jsonl; PATH#RUN_ID for one run of several)",
    )
    d.add_argument("head", help="head run: same forms as base")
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
    d.add_argument(
        "--local",
        action="store_true",
        help="load both runs and compare them here (the library's limits), not on the server",
    )
    d.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help="times to retry a busy server (429), waiting its Retry-After, at most "
        f"{MAX_RETRY_WAIT:g} s each (default %(default)s)",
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
