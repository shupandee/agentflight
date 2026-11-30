"""Token usage from provider responses, normalised to AgentFlight's convention.

AgentFlight's ``tokens_in`` is always the **total** input of a model call, cached tokens
included. ``cache_read_tokens`` (input served from the provider's prompt cache) and
``cache_write_tokens`` (input written to it) are sub-counts of it, so the new, uncached
input is ``tokens_in - cache_read_tokens - cache_write_tokens``.

Providers report input in one of two conventions:

* **Input includes cache** (OpenAI Chat Completions ``prompt_tokens`` with
  ``prompt_tokens_details.cached_tokens``; OpenAI Responses ``input_tokens`` with
  ``input_tokens_details.cached_tokens``; LangChain ``usage_metadata`` ``input_tokens``
  with ``input_token_details.cache_read`` / ``cache_creation``): ``tokens_in`` is the
  reported input, unchanged.
* **Input excludes cache** (Anthropic Messages ``input_tokens`` next to
  ``cache_read_input_tokens`` and ``cache_creation_input_tokens``):
  ``tokens_in = input_tokens + cache_read + cache_write``.

Counts must be non-negative integers; anything else (negative, bool, float, string) is
treated as not reported, never as 0.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

MAX_COUNT = 2**63 - 1


def count(value: Any) -> int | None:
    """``value`` if it is a non-negative integer token count, else None."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= MAX_COUNT else None


@dataclass(frozen=True)
class Usage:
    """Token counts of one model call in AgentFlight's convention (None: not reported)."""

    tokens_in: int | None = None
    tokens_out: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None


def _get(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _has(obj: Any, key: str) -> bool:
    if obj is None:
        return False
    if isinstance(obj, Mapping):
        return key in obj
    return getattr(obj, key, None) is not None


def total_input(
    input_tokens: int | None,
    cache_read_tokens: int | None,
    cache_write_tokens: int | None,
    *,
    input_includes_cache: bool,
) -> int | None:
    """``tokens_in`` in AgentFlight's convention from a provider's input count."""
    if input_includes_cache or input_tokens is None:
        return input_tokens
    total = input_tokens + (cache_read_tokens or 0) + (cache_write_tokens or 0)
    return total if total <= MAX_COUNT else None


def normalize_usage(usage: Any) -> Usage:
    """Read a provider usage object or dict (see the module docstring for the conventions
    recognised). Never raises; unknown shapes give an empty :class:`Usage`."""
    try:
        return _normalize(usage)
    except Exception:
        return Usage()


def _normalize(usage: Any) -> Usage:
    if usage is None:
        return Usage()
    # Anthropic Messages: input_tokens excludes cache reads and writes.
    if _has(usage, "cache_read_input_tokens") or _has(usage, "cache_creation_input_tokens"):
        read = count(_get(usage, "cache_read_input_tokens"))
        write = count(_get(usage, "cache_creation_input_tokens"))
        return Usage(
            tokens_in=total_input(
                count(_get(usage, "input_tokens")), read, write, input_includes_cache=False
            ),
            tokens_out=count(_get(usage, "output_tokens")),
            cache_read_tokens=read,
            cache_write_tokens=write,
        )
    # OpenAI Chat Completions: prompt_tokens includes cached tokens.
    if _has(usage, "prompt_tokens") or _has(usage, "completion_tokens"):
        details = _get(usage, "prompt_tokens_details")
        return Usage(
            tokens_in=count(_get(usage, "prompt_tokens")),
            tokens_out=count(_get(usage, "completion_tokens")),
            cache_read_tokens=count(_get(details, "cached_tokens")),
        )
    # LangChain usage_metadata: input_tokens includes cache; details split it.
    details = _get(usage, "input_token_details")
    if details is not None and (_has(details, "cache_read") or _has(details, "cache_creation")):
        return Usage(
            tokens_in=count(_get(usage, "input_tokens")),
            tokens_out=count(_get(usage, "output_tokens")),
            cache_read_tokens=count(_get(details, "cache_read")),
            cache_write_tokens=count(_get(details, "cache_creation")),
        )
    # OpenAI Responses API: input_tokens includes cached tokens.
    details = _get(usage, "input_tokens_details")
    return Usage(
        tokens_in=count(_get(usage, "input_tokens")),
        tokens_out=count(_get(usage, "output_tokens")),
        cache_read_tokens=count(_get(details, "cached_tokens")),
    )
