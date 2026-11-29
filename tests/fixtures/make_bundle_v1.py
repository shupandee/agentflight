"""Regenerate the committed schema_version 1 bundles (bundle-v1.jsonl, bundle-v1.jsonl.gz).

Not run by the test suite. The committed files are the reference: once released, a
``schema_version: 1`` bundle must keep importing with the same ``content_sha256`` values,
so don't regenerate them for a format change; add a new version and new fixtures instead.

Records runs with the SDK through the real ingest API into a temporary SQLite file, then
writes both bundles with ``agentflight-server export`` (the plain one and ``--gzip``):

    python tests/fixtures/make_bundle_v1.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

import agentflight
from agentflight.server import create_app
from agentflight.server.cli import migrate
from agentflight.server.db import make_engine
from agentflight.server.settings import Settings

HERE = Path(__file__).resolve().parent


@agentflight.tool
def lookup(city: str) -> str:
    table = {"delhi": "31C, sunny", "zürich": "4C, Nebel ☁"}
    try:
        return table[city]
    except KeyError:
        raise LookupError(f"no weather for {city!r}") from None


def record() -> None:
    with agentflight.run("weather-agent", metadata={"team": "fixtures", "v": 1}):
        with agentflight.llm_call("fake-model-1", [{"role": "user", "content": "Delhi?"}]) as c:
            c.record("CALL lookup delhi", tokens_in=3, tokens_out=3, cost_usd=0.000012)
        agentflight.decision("call_tool", {"tool": "lookup", "city": "delhi"}, reason="asked")
        lookup("delhi")
        agentflight.state_change("messages", 3, old=2)
        with agentflight.run("sub-agent: translate"):
            with agentflight.llm_call("fake-model-1", [{"role": "user", "content": "Zürich"}]) as c:
                c.record({"text": "Zürich ☁", "score": 2.0, "p": 0.25}, tokens_in=1, tokens_out=2)
            lookup("zürich")
    try:
        with agentflight.run("failing-agent", metadata={"team": "fixtures"}):
            lookup("atlantis")
    except LookupError:
        pass


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        url = f"sqlite:///{tmp}/fixture.db"
        migrate(url=url)
        engine = make_engine(url)
        app = create_app(engine, Settings(auth_disabled=True))
        with TestClient(app) as api:
            agentflight.configure(
                exporter=agentflight.AgentFlightExporter("http://testserver", client=api),
                batch=False,
            )
            record()
            agentflight.shutdown()
        engine.dispose()
        env = dict(os.environ, AGENTFLIGHT_DATABASE_URL=url)
        cli = [sys.executable, "-m", "agentflight.server.cli", "export", "--max-runs", "10"]
        subprocess.run([*cli, "-o", str(HERE / "bundle-v1.jsonl")], env=env, check=True)
        subprocess.run(
            [*cli, "--gzip", "-o", str(HERE / "bundle-v1.jsonl.gz")], env=env, check=True
        )


if __name__ == "__main__":
    main()
