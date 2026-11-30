"""AgentFlight: a black box recorder for AI agents."""

from agentflight.diff import DiffOptions, DiffTooLarge, RunDiff, diff_runs
from agentflight.exporter import AgentFlightExporter
from agentflight.replayer import (
    ForkSession,
    Recording,
    RedactedInputError,
    ReplayDivergence,
    ReplayedError,
    ReplayError,
    ReplaySession,
    fork,
    replay,
)
from agentflight.sdk import (
    LLMCall,
    Recorder,
    RunHandle,
    configure,
    decision,
    error,
    failure_id,
    flush,
    get_recorder,
    llm_call,
    redact_fields,
    run,
    shutdown,
    state_change,
    tool,
)

__all__ = [
    "AgentFlightExporter",
    "DiffOptions",
    "DiffTooLarge",
    "ForkSession",
    "LLMCall",
    "Recorder",
    "Recording",
    "RedactedInputError",
    "ReplayDivergence",
    "ReplayError",
    "ReplaySession",
    "ReplayedError",
    "RunDiff",
    "RunHandle",
    "configure",
    "decision",
    "diff_runs",
    "error",
    "failure_id",
    "flush",
    "fork",
    "get_recorder",
    "llm_call",
    "redact_fields",
    "replay",
    "run",
    "shutdown",
    "state_change",
    "tool",
]

__version__ = "0.4.1"
