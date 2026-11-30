"""Span attribute keys used by the AgentFlight SDK and server."""

from __future__ import annotations

PREFIX = "agentflight."

KIND = "agentflight.kind"
RUN_NAME = "agentflight.run.name"
RUN_METADATA = "agentflight.run.metadata"
# On the run span: spans of this run the SDK dropped because its export queue was full,
# counted up to the moment the run ended (best effort; see the README).
RUN_DROPPED_SPANS = "agentflight.run.dropped_spans"
# On the run span of a sub-agent (child) run: the run that started it, and the span of that
# run that was open when it did (so a viewer can show where the child was spawned).
RUN_PARENT_RUN_ID = "agentflight.run.parent_run_id"
RUN_PARENT_SPAN_ID = "agentflight.run.parent_span_id"
# How the parent was found: "explicit" (the sender said so: the SDK, or the attributes
# above on any span) or "inferred" (the server read it from OTLP span links). Set by the
# server's OTLP ingest; a run span without it is explicit.
RUN_PARENT_SOURCE = "agentflight.run.parent_source"
PARENT_EXPLICIT = "explicit"
PARENT_INFERRED = "inferred"

LLM_MODEL = "agentflight.llm.model"
LLM_MESSAGES = "agentflight.llm.messages"
LLM_RESPONSE = "agentflight.llm.response"
LLM_TOKENS_IN = "agentflight.llm.tokens_in"
LLM_TOKENS_OUT = "agentflight.llm.tokens_out"
LLM_COST_USD = "agentflight.llm.cost_usd"
# Sub-counts of LLM_TOKENS_IN, which is always the total input including cached tokens:
# input read from the provider's prompt cache, and input written to it. Non-negative
# integers; absent when the provider didn't report them (never 0 by default).
LLM_CACHE_READ_TOKENS = "agentflight.llm.cache_read_tokens"
LLM_CACHE_WRITE_TOKENS = "agentflight.llm.cache_write_tokens"
LLM_PARAMS = "agentflight.llm.params"

# Which integration produced a span (e.g. "openai", "langgraph"); unset for manual calls.
INTEGRATION = "agentflight.integration"

TOOL_NAME = "agentflight.tool.name"
TOOL_ARGS = "agentflight.tool.args"
TOOL_RESULT = "agentflight.tool.result"

DECISION_NAME = "agentflight.decision.name"
DECISION_CHOICE = "agentflight.decision.choice"
DECISION_REASON = "agentflight.decision.reason"

STATE_KEY = "agentflight.state.key"
STATE_OLD = "agentflight.state.old"
STATE_NEW = "agentflight.state.new"

NODE_NAME = "agentflight.node.name"
NODE_STEP = "agentflight.node.step"
NODE_INPUT = "agentflight.node.input"
NODE_OUTPUT = "agentflight.node.output"

# Agents: a ``node`` span with AGENT_NAME is an agent (lead agent, worker, sub-agent) and
# gets a box in the agents view. The rest are optional. None of these are protected from
# server-side redaction. An agent's prompt and final report are NODE_INPUT / NODE_OUTPUT.
AGENT_PREFIX = "agentflight.agent."
AGENT_NAME = "agentflight.agent.name"  # required marker
AGENT_TASK = "agentflight.agent.task"  # short human title of the assigned task
AGENT_MODEL = "agentflight.agent.model"  # model the agent ran on
# Span id of the tool call / step (in the parent agent) that launched this agent. Used when
# the agent node isn't nested under it (e.g. posted under the run's root span).
AGENT_LAUNCH_SPAN_ID = "agentflight.agent.launch_span_id"

ERROR_TYPE = "agentflight.error.type"
ERROR_MESSAGE = "agentflight.error.message"
# Same id on every event caused by one underlying exception (tool span, agent log, run).
FAILURE_ID = "agentflight.failure.id"

# Replay and fork (see agentflight.replayer)
REPLAY_SOURCE_RUN = "agentflight.replay.source_run"  # on the run: the recording it replays
REPLAY_MODE = "agentflight.replay.mode"  # on the run: "replay" or "fork"
REPLAY_FORK_STEP = "agentflight.replay.fork_step"  # on the run, for forks
# on the run: "live" when the replay was allowed to go live past a server-redacted input
REPLAY_ON_REDACTED_INPUT = "agentflight.replay.on_redacted_input"
# On the run, with on_divergence="live": first step that didn't match, and why
REPLAY_DIVERGED_AT = "agentflight.replay.diverged_at"
REPLAY_DIVERGENCE = "agentflight.replay.divergence"
REPLAY_STEP = "agentflight.replay.step"  # on llm/tool spans: step index in the recording
# On llm/tool spans: "cached" (served from the recording), "override" (fork output) or "live"
REPLAY_SOURCE = "agentflight.replay.source"

# Import provenance, written by the server on the root span of an imported run (see
# agentflight-server import). Never redacted, never part of a bundle's content_sha256
# (bundle.HASH_IGNORED_ATTRIBUTES). Ingest strips any agentflight.import.* a client sends,
# and import replaces any found in a bundle.
IMPORT_PREFIX = "agentflight.import."
IMPORT_BUNDLE_ID = "agentflight.import.bundle_id"  # the bundle it came from
IMPORT_IMPORTED_AT = "agentflight.import.imported_at_ns"  # server clock, ns
IMPORT_ORIGINAL_RUN_ID = "agentflight.import.original_run_id"  # set when the id was remapped
# With remap: a parent / replay source run id that wasn't in the bundle. The link is cleared
# (the id could name an unrelated run here) and the bundle's value kept in these.
IMPORT_ORIGINAL_PARENT_RUN_ID = "agentflight.import.original_parent_run_id"
IMPORT_ORIGINAL_REPLAY_SOURCE_RUN = "agentflight.import.original_replay_source_run"

# JSON object: attribute key -> {original_length, stored_length, reason}
TRUNCATED = "agentflight.truncated"

# Event kinds
RUN = "run"
LLM = "llm"
TOOL = "tool"
DECISION = "decision"
STATE = "state"
ERROR = "error"
NODE = "node"  # a graph or graph node (LangGraph)
