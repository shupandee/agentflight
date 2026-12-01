"""Release smoke test: the built artifacts, then a clean install, end to end.

Three ways to run it (the venvs are temporary and removed afterwards)::

    python scripts/smoke_release.py dist/            # before an upload
    python scripts/smoke_release.py --pypi 0.4.0     # after one, from PyPI only
    python scripts/smoke_release.py --installed      # the end-to-end part only, in this
                                                     # interpreter (used by the two above)

With a dist directory it runs ``twine check --strict`` on the sdist and the wheel (twine
must be installed for this interpreter), checks that both carry the Apache-2.0 ``LICENSE``
and ``License-Expression: Apache-2.0`` with no license classifier, installs the wheel with
the ``server`` extra into a fresh virtualenv outside the source tree, and runs the
end-to-end test and ``scripts/smoke_installed.py`` there. With ``--pypi`` it does the same
from ``pip install --no-cache-dir agentflight-sdk[server]==VERSION``.

The end-to-end test: version and metadata, ``migrate`` and ``serve`` (from 0.4.1 with the
server's key in ``AGENTFLIGHT_ADMIN_API_KEY`` and a client's ingest key in the inherited
``AGENTFLIGHT_API_KEY``, which must stay ingest-only), two recorded runs, a
mixed batch (``202``: good spans stored, the bad one rejected), diff (API, and the CLI's
exit codes 1 and 0), export (API and CLI), CLI import into a fresh database with the same
``content_sha256`` values, an HTTP dry-run import (``unchanged``), and the viewer's
security headers on ``/ui/login``, ``/ui/runs/...`` and ``/ui/diff``. From 0.5.0 also the
agents view on a hook-shaped run (a lead agent with a sub-agent, own vs inclusive totals,
a failed agent, an orphan "running" group, cache sub-counts within ``tokens_in``, the
Agents tab and the failed agent's subtree page) and its ``413`` cap
(``AGENTFLIGHT_MAX_AGENT_VIEW_SPANS``). Exits non-zero on the first failure.
"""

from __future__ import annotations

import argparse
import email.parser
import gzip
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import venv
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DIST = "agentflight-sdk"
JSON = "application/json"
SECURITY_HEADERS = (
    "content-security-policy",
    "x-content-type-options",
    "x-frame-options",
    "referrer-policy",
)


def check(condition: bool, what: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL: {what}")
    print(f"ok: {what}", flush=True)


# --- artifacts -------------------------------------------------------------------------


def _metadata(text: str) -> Any:
    return email.parser.Parser().parsestr(text, headersonly=True)


def _check_license(where: str, license_text: str, metadata_text: str) -> str:
    check(
        "Apache License" in license_text and "Version 2.0, January 2004" in license_text,
        f"{where}: LICENSE is the Apache 2.0 text",
    )
    meta = _metadata(metadata_text)
    check(
        meta["License-Expression"] == "Apache-2.0",
        f"{where}: License-Expression: {meta['License-Expression']}",
    )
    classifiers = [c for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    check(not classifiers, f"{where}: no license classifier {classifiers}")
    return str(meta["Version"])


def check_artifacts(dist: Path) -> tuple[Path, str]:
    wheels, sdists = sorted(dist.glob("*.whl")), sorted(dist.glob("*.tar.gz"))
    check(len(wheels) == 1 and len(sdists) == 1, f"one wheel and one sdist in {dist}")
    wheel, sdist = wheels[0], sdists[0]
    twine = subprocess.run(
        [sys.executable, "-m", "twine", "check", "--strict", str(wheel), str(sdist)],
        capture_output=True,
        text=True,
    )
    print(twine.stdout.strip())
    check(twine.returncode == 0, f"twine check --strict on both {twine.stderr.strip()[-300:]}")
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        info = next(n for n in names if re.fullmatch(r"[^/]+\.dist-info/METADATA", n))
        lic = [n for n in names if re.fullmatch(r"[^/]+\.dist-info/licenses/LICENSE", n)]
        check(len(lic) == 1, f"wheel: {lic[0] if lic else 'no LICENSE'}")
        wheel_version = _check_license("wheel", zf.read(lic[0]).decode(), zf.read(info).decode())
    with tarfile.open(sdist) as tf:
        top = tf.getnames()[0].split("/")[0]

        def read(name: str) -> str:
            member = tf.extractfile(f"{top}/{name}")
            assert member is not None
            return member.read().decode()

        check(f"{top}/LICENSE" in tf.getnames(), f"sdist: {top}/LICENSE")
        sdist_version = _check_license("sdist", read("LICENSE"), read("PKG-INFO"))
    check(wheel_version == sdist_version, f"wheel and sdist are both {wheel_version}")
    return wheel, wheel_version


@contextmanager
def fresh_venv() -> Iterator[Path]:
    where = Path(tempfile.mkdtemp(prefix="agentflight-release-"))
    try:
        venv.create(where / "venv", with_pip=True, clear=True)
        yield where / "venv" / "bin" / "python"
    finally:
        shutil.rmtree(where, ignore_errors=True)


def run_in(python: Path, requirement: str, version: str, *pip_args: str) -> None:
    pip = [str(python), "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    subprocess.run([*pip, *pip_args, requirement], check=True)
    check(True, f"installed {requirement} into a fresh venv ({python.parent.parent})")
    cwd = python.parent.parent  # outside the source tree: the install is imported
    for script, args in (
        (Path(__file__).resolve(), ["--installed", "--expect-version", version]),
        (ROOT / "scripts" / "smoke_installed.py", []),
    ):
        print(f"--- {script.name} {' '.join(args)}", flush=True)
        result = subprocess.run([str(python), str(script), *args], cwd=cwd)
        check(result.returncode == 0, f"{script.name} in the fresh venv")


# --- end to end, in the installed package ----------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def request(
    url: str,
    key: str | None = None,
    data: bytes | None = None,
    content_type: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    if key:
        req.add_header("Authorization", f"Bearer {key}")
    if content_type:
        req.add_header("Content-Type", content_type)
    try:
        with _OPENER.open(req, timeout=30) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def _hashes(path: Path) -> dict[str, str]:
    from agentflight import bundle

    with path.open("rb") as fh:
        return {
            r.data["run"]["id"]: r.data["content_sha256"]
            for r in bundle.read(fh)
            if r.type == "run"
        }


def _check_headers(path: str, headers: dict[str, str]) -> None:
    missing = [h for h in SECURITY_HEADERS if h not in headers]
    check(not missing, f"{path}: viewer security headers ({', '.join(SECURITY_HEADERS)})")
    csp = headers["content-security-policy"]
    check("default-src 'none'" in csp and "script-src 'self'" in csp, f"{path}: CSP {csp[:40]}...")


def installed(expect_version: str | None) -> None:
    from importlib import metadata

    import agentflight
    from agentflight import bundle

    here = Path(agentflight.__file__).resolve()
    check(ROOT / "src" not in here.parents, f"agentflight imported from an install ({here})")
    meta = metadata.metadata(DIST)
    version = expect_version or meta["Version"]
    check(agentflight.__version__ == version, f"agentflight.__version__ == {version!r}")
    check(meta["Version"] == version, f"{DIST} metadata version {meta['Version']}")
    check(meta["License-Expression"] == "Apache-2.0", "installed License-Expression Apache-2.0")
    bindir = Path(sys.executable).parent
    server, cli = str(bindir / "agentflight-server"), str(bindir / "agentflight")
    work = Path(tempfile.mkdtemp(prefix="agentflight-e2e-"))
    key = secrets.token_hex(32)
    env = dict(os.environ, AGENTFLIGHT_DATABASE_URL=f"sqlite:///{work / 'smoke.db'}")
    # 0.4.1+: client and server on one machine. The server's all-permission key is
    # AGENTFLIGHT_ADMIN_API_KEY; the inherited AGENTFLIGHT_API_KEY is a client's ingest key,
    # also listed (scoped) in AGENTFLIGHT_API_KEYS, which the server must ignore.
    single_machine = _version(version) >= (0, 4, 1)
    client_key = secrets.token_hex(32)
    if single_machine:
        env.update(
            AGENTFLIGHT_ADMIN_API_KEY=key,
            AGENTFLIGHT_API_KEY=client_key,
            AGENTFLIGHT_API_KEYS=f"{client_key}:ingest",
        )
    else:
        env.update(AGENTFLIGHT_API_KEY=key)
        env.pop("AGENTFLIGHT_ADMIN_API_KEY", None)
        env.pop("AGENTFLIGHT_API_KEYS", None)
    agents_release = _version(version) >= (0, 5, 0)
    if agents_release:
        env["AGENTFLIGHT_MAX_AGENT_VIEW_SPANS"] = str(AGENT_VIEW_CAP)
    subprocess.run([server, "migrate"], cwd=work, env=env, check=True, capture_output=True)
    check(True, "agentflight-server migrate")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    base = f"http://127.0.0.1:{port}"
    log = (work / "server.log").open("w")
    proc = subprocess.Popen(
        [server, "serve", "--port", str(port)], cwd=work, env=env, stdout=log, stderr=log
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if request(f"{base}/ready")[0] == 200:
                    break
            except OSError:
                pass
            if time.monotonic() > deadline or proc.poll() is not None:
                raise SystemExit("FAIL: server did not become ready")
            time.sleep(0.2)
        health = json.loads(request(f"{base}/health")[2])
        check(health["version"] == version, f"/health version {health['version']}")
        if single_machine:
            one = {
                "trace_id": secrets.token_hex(16),
                "span_id": secrets.token_hex(8),
                "name": "run:client",
                "start_time_ns": 1,
                "end_time_ns": 2,
                "attributes": {"agentflight.kind": "run"},
            }
            status = request(
                f"{base}/v1/spans", client_key, json.dumps({"spans": [one]}).encode(), JSON
            )[0]
            check(status == 202, f"the client's ingest key ingests ({status})")
            status = request(f"{base}/v1/runs", client_key)[0]
            check(status == 403, f"the client's ingest key can't read ({status})")

        agentflight.configure(base, api_key=key)

        @agentflight.tool
        def add(a: int, b: int) -> int:
            return a + b

        run_ids = []
        for n in (3, 4):
            with agentflight.run("release-smoke", metadata={"n": n}) as run:
                with agentflight.llm_call("m", [{"role": "user", "content": f"2+{n}"}]) as call:
                    call.record("CALL add", tokens_in=3, tokens_out=2, cost_usd=0.0001)
                check(add(2, n) == 2 + n, f"recorded tool add(2, {n})")
            run_ids.append(run.run_id)
        check(agentflight.flush(timeout_millis=10_000), "flush")
        agentflight.shutdown()
        a, b = run_ids
        detail = json.loads(request(f"{base}/v1/runs/{a}", key)[2])
        check(
            detail["status"] == "ok" and detail["event_count"] == 3,
            f"GET /v1/runs/{{id}}: {detail['status']}, {detail['event_count']} events",
        )

        # One span nested past the 100-level limit among good ones: only it is rejected.
        deep: Any = "leaf"
        for _ in range(101):
            deep = [deep]
        trace = secrets.token_hex(16)

        def span(i: int, **attributes: Any) -> dict[str, Any]:
            return {
                "trace_id": trace,
                "span_id": f"{i:016x}",
                "name": f"s{i}",
                "start_time_ns": 1,
                "end_time_ns": 2,
                "attributes": attributes,
            }

        batch = {"spans": [span(1, **{"agentflight.kind": "run"}), span(2, x=deep), span(3)]}
        status, _, body = request(
            f"{base}/v1/spans", key, json.dumps(batch).encode(), "application/json"
        )
        reply = json.loads(body)
        check(
            status == 202
            and (reply["accepted"], reply["rejected"]) == (2, 1)
            and "nested more than 100" in (reply["error_message"] or ""),
            f"mixed batch: {status}, accepted {reply.get('accepted')}, "
            f"rejected {reply.get('rejected')}",
        )
        stored = json.loads(request(f"{base}/v1/runs/{trace}", key)[2])
        check(stored["event_count"] == 2, "the two good spans of the mixed batch are stored")

        status, _, body = request(f"{base}/v1/runs/{a}/diff/{b}", key)
        check(status == 200 and json.loads(body)["status"] == "different", "GET diff: different")
        for head, code in ((b, 1), (a, 0)):
            done = subprocess.run(
                [cli, "diff", a, head, "--endpoint", base, "--api-key", key],
                capture_output=True,
                text=True,
            )
            check(done.returncode == code, f"agentflight diff exits {done.returncode} ({code})")

        status, _, body = request(f"{base}/v1/runs/{a}/export", key)
        records = list(bundle.read(io.BytesIO(body)))
        header = records[0].data
        check(
            status == 200
            and header["schema_version"] == 1
            and header["agentflight_version"] == version,
            f"GET /v1/runs/{{id}}/export: {len(records)} records, schema_version 1",
        )
        exported = work / "all.afb.jsonl.gz"
        subprocess.run(
            [server, "export", "-o", str(exported)],
            cwd=work,
            env=env,
            check=True,
            capture_output=True,
        )
        check(gzip.decompress(exported.read_bytes())[:1] == b"{", "agentflight-server export (gz)")
        hashes = _hashes(exported)
        runs = 4 if single_machine else 3  # plus the client key's run
        check(len(hashes) == runs, f"the export holds {len(hashes)} runs")

        copy_env = dict(env, AGENTFLIGHT_DATABASE_URL=f"sqlite:///{work / 'copy.db'}")
        subprocess.run([server, "migrate"], cwd=work, env=copy_env, check=True, capture_output=True)
        done = subprocess.run(
            [server, "import", str(exported)],
            cwd=work,
            env=copy_env,
            capture_output=True,
            text=True,
        )
        check(done.returncode == 0, "agentflight-server import into a fresh database")
        again = work / "copy.afb.jsonl"
        subprocess.run(
            [server, "export", "-o", str(again)],
            cwd=work,
            env=copy_env,
            check=True,
            capture_output=True,
        )
        check(_hashes(again) == hashes, "the imported copy has the same content_sha256 values")
        status, _, body = request(
            f"{base}/v1/import?dry_run=true", key, exported.read_bytes(), bundle.MEDIA_TYPE
        )
        statuses = {r["status"] for r in json.loads(body)["runs"]}
        check(status == 200 and statuses == {"unchanged"}, f"HTTP dry-run import: {statuses}")

        status, headers, _ = request(base + "/ui/login")
        check(status == 200, "GET /ui/login")
        _check_headers("/ui/login", headers)
        status, headers, _ = request(
            base + "/ui/login",
            data=f"key={key}".encode(),
            content_type="application/x-www-form-urlencoded",
            headers={"Origin": base},
        )
        cookie = headers.get("set-cookie", "").split(";")[0]
        check(status == 303 and "=" in cookie, f"viewer sign-in ({status})")
        for path in (f"/ui/runs/{a}", f"/ui/diff?base={a}&head={b}"):
            status, headers, page = request(base + path, headers={"Cookie": cookie})
            check(status == 200 and a.encode() in page, f"GET {path.split('?')[0]} signed in")
            _check_headers(path.split("?")[0], headers)
        if agents_release:
            check_agents(base, key, cookie)
    finally:
        proc.terminate()
        proc.wait(10)
        log.close()
    tracebacks = [
        line for line in (work / "server.log").read_text().splitlines() if "Traceback" in line
    ]
    check(not tracebacks, "no tracebacks in the server log")
    if single_machine:
        text = (work / "server.log").read_text()
        check(
            "AGENTFLIGHT_API_KEY is ignored by the server because AGENTFLIGHT_ADMIN_API_KEY is set"
            in text
            and "deprecated" not in text,
            "the server logged that it ignores AGENTFLIGHT_API_KEY",
        )
        check(key not in text and client_key not in text, "no key in the server log")
    shutil.rmtree(work, ignore_errors=True)
    print("end-to-end smoke test passed", flush=True)


AGENT_VIEW_CAP = 40  # AGENTFLIGHT_MAX_AGENT_VIEW_SPANS for the smoke server


def check_agents(base: str, key: str, cookie: str) -> None:
    """0.5.0+: the agents view and cached-token totals on a run posted the way a hook
    posts it (agent nodes under the root span, linked by launch_span_id)."""
    trace = secrets.token_hex(16)
    ids = iter(range(1, 1000))

    def span(parent: str | None, name: str, status: str = "ok", **attrs: Any) -> dict[str, Any]:
        n = next(ids)
        out: dict[str, Any] = {
            "trace_id": trace,
            "span_id": f"{n:016x}",
            "parent_span_id": parent,
            "name": name,
            "start_time_ns": 1_000 * n,
            "end_time_ns": 1_000 * n + 500,
            "status": status,
            "attributes": attrs,
        }
        if status == "error":
            out["status_message"] = f"{name} failed"
        return out

    def llm(parent: str, tokens_in: int, read: int | None, write: int | None) -> dict[str, Any]:
        cache = {}
        if read is not None:
            cache["agentflight.llm.cache_read_tokens"] = read
        if write is not None:
            cache["agentflight.llm.cache_write_tokens"] = write
        return span(
            parent,
            "llm:m",
            **{
                "agentflight.kind": "llm",
                "agentflight.llm.model": "m",
                "agentflight.llm.tokens_in": tokens_in,
                "agentflight.llm.tokens_out": 10,
                **cache,
            },
        )

    def agent(name: str, status: str = "ok", **attrs: Any) -> dict[str, Any]:
        return span(
            root["span_id"],
            f"agent:{name}",
            status,
            **{"agentflight.kind": "node", "agentflight.agent.name": name, **attrs},
        )

    root = span(None, "run:agents-smoke", **{"agentflight.kind": "run"})
    lead = agent("lead", **{"agentflight.agent.task": "lead the work"})
    launch = span(
        lead["span_id"],
        "tool:Agent",
        **{"agentflight.kind": "tool", "agentflight.tool.name": "Agent"},
    )
    worker = agent("worker", **{"agentflight.agent.launch_span_id": launch["span_id"]})
    failure = {"agentflight.failure.id": secrets.token_hex(8)}  # one failure, two spans
    failed = agent("broken", "error", **failure)
    solo = agent("solo")  # more own tokens than lead, fewer than lead with its sub-agent
    missing = f"{next(ids):016x}"  # an agent node not received (yet)
    spans = [
        root,
        lead,
        llm(lead["span_id"], 1_000, 600, 100),
        launch,
        worker,
        llm(worker["span_id"], 5_000, 4_000, 500),
        failed,
        span(failed["span_id"], "tool:Bash", "error", **{"agentflight.kind": "tool", **failure}),
        llm(missing, 700, None, None),
        solo,
        llm(solo["span_id"], 2_000, None, None),
    ]
    status = request(f"{base}/v1/spans", key, json.dumps({"spans": spans}).encode(), JSON)[0]
    check(status == 202, f"agents run ingested ({status})")

    status, _, body = request(f"{base}/v1/runs/{trace}/agents", key)
    check(status == 200, f"GET /v1/runs/{{id}}/agents ({status})")
    view = json.loads(body)
    boxes = {b["name"] if b["type"] == "agent" else b["type"]: b for b in view["agents"]}
    check(
        view["agent_count"] == 4 and view["pending_count"] == 1,
        f"4 agents and 1 running group ({view['agent_count']}, {view['pending_count']})",
    )
    w, ld = boxes["worker"], boxes["lead"]
    check(w["parent"] == lead["span_id"], "the sub-agent's parent comes from launch_span_id")
    check(
        (ld["tokens_in"], ld["own"]["tokens_in"]) == (6_000, 1_000)
        and w["tokens_in"] == w["own"]["tokens_in"] == 5_000,
        f"own vs inclusive: lead {ld['own']['tokens_in']} own / {ld['tokens_in']} inclusive",
    )
    by_tokens = json.loads(request(f"{base}/v1/runs/{trace}/agents?sort=tokens", key)[2])
    order = [b["name"] for b in by_tokens["agents"] if b["parent"] == "main" and b["name"]]
    check(
        order.index("solo") < order.index("lead"),
        f"sort=tokens uses own tokens: {order} (lead has more only with its sub-agent)",
    )
    check(
        boxes["broken"]["status"] == "error"
        and (boxes["broken"]["errors"], boxes["broken"]["error_events"]) == (1, 2),
        "the failed agent is error: 1 failure (shared failure id), 2 error events",
    )
    pending = boxes["pending"]
    check(
        pending["span_id"] == missing
        and pending["tokens_in"] == 700
        and pending["status"] == "unknown",  # "running" while the run is open
        "the orphan group is a box keyed by the missing parent (run ended: unknown)",
    )
    main = boxes["root"]
    run = json.loads(request(f"{base}/v1/runs/{trace}?events_limit=1", key)[2])
    check(
        main["tokens_in"] == run["tokens_in"] == 8_700
        and (run["tokens_cache_read"], run["tokens_cache_write"]) == (4_600, 600),
        "main = run totals, orphan included; run cache totals 4,600 / 600",
    )
    for b in view["agents"]:
        if b["tokens_new_input"] is not None:
            parts = b["tokens_new_input"] + (b["tokens_cache_read"] or 0)
            parts += b["tokens_cache_write"] or 0
            check(
                parts == b["tokens_in"] and not b["cache_counts_exceed_input"],
                f"{b['id'][:20]}: new input + cache read + cache write == tokens_in",
            )

    status, headers, page = request(f"{base}/ui/runs/{trace}/agents", headers={"Cookie": cookie})
    check(status == 200 and b"most own tokens" in page, "GET /ui/runs/{id}/agents signed in")
    _check_headers("/ui/runs/{id}/agents", headers)
    path = f"/ui/runs/{trace}?span={failed['span_id']}"
    status, headers, page = request(base + path, headers={"Cookie": cookie})
    check(
        status == 200 and b'class="focus t-agent s-error' in page,
        "the failed agent's subtree page has the error status class",
    )
    _check_headers("/ui/runs/{id}?span=", headers)

    big = secrets.token_hex(16)
    many = [
        {
            "trace_id": big,
            "span_id": f"{i + 1:016x}",
            "name": f"s{i}",
            "start_time_ns": 1,
            "end_time_ns": 2,
            "attributes": {"agentflight.kind": "run" if i == 0 else "tool"},
        }
        for i in range(AGENT_VIEW_CAP + 1)
    ]
    status = request(f"{base}/v1/spans", key, json.dumps({"spans": many}).encode(), JSON)[0]
    check(status == 202, f"a run over the cap ingested ({status})")
    status, _, body = request(f"{base}/v1/runs/{big}/agents", key)
    check(
        status == 413 and b"AGENTFLIGHT_MAX_AGENT_VIEW_SPANS" in body,
        f"GET /v1/runs/{{id}}/agents over the cap: {status}",
    )
    status, _, page = request(f"{base}/ui/runs/{big}/agents", headers={"Cookie": cookie})
    check(
        status == 413 and b"too large for the agents view" in page,
        f"Agents tab over the cap: {status}",
    )


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("dist", nargs="?", type=Path, help="directory with the sdist and wheel")
    what.add_argument("--pypi", metavar="VERSION", help="install this version from PyPI")
    what.add_argument("--installed", action="store_true", help="end-to-end test only, here")
    parser.add_argument("--expect-version", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.installed:
        installed(args.expect_version)
    elif args.pypi:
        with fresh_venv() as python:
            run_in(python, f"{DIST}[server]=={args.pypi}", args.pypi, "--no-cache-dir")
    else:
        wheel, version = check_artifacts(args.dist)
        with fresh_venv() as python:
            run_in(python, f"{wheel.resolve()}[server]", version)
    print("release smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
