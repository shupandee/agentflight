"""JSON helpers that bound nesting depth and catch invalid Unicode, without recursion.

Python's ``json.loads`` recurses once per nesting level and raises ``RecursionError``
(not ``ValueError``) around a thousand levels; walking such a value recursively fails the
same way. A JSON string can also hold a lone UTF-16 surrogate (``"\\ud800"``), which
decodes to a Python ``str`` that can't be encoded as UTF-8, so it can't be stored, hashed
or sent. These helpers check both explicitly:

- :func:`text_depth` scans JSON text for its deepest nesting (brackets outside strings)
  without parsing it, so :func:`loads` refuses too-deep text *before* ``json.loads``;
- :func:`value_depth` and :func:`has_lone_surrogate` walk a decoded value iteratively.

Pure (no server imports), like :mod:`agentflight.bundle`.
"""

from __future__ import annotations

import json
import re
from itertools import accumulate
from typing import Any

MAX_DEPTH = 100
"""Deepest nesting of objects and arrays accepted in an attribute value (ingest) or a
JSON payload decoded by the server. ``[]`` is depth 1, a scalar depth 0."""

_STRING_BYTES = re.compile(rb'"[^"\\]*(?:\\.[^"\\]*)*"')
_STRING_TEXT = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"')
_KEEP = b"[]{}"
_DELETE_BYTES = bytes(b for b in range(256) if b not in _KEEP)
_DELETE_TEXT = {c: None for c in range(128) if bytes([c]) not in _KEEP}
_OPEN = frozenset(b"[{")
# a \u escape of a UTF-16 surrogate (lone or paired; pairs decode to one character)
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89abcdefABCDEF][0-9a-fA-F]{2}")


class TooDeep(ValueError):
    """JSON nested deeper than allowed (a ``ValueError``, like invalid JSON)."""


def text_depth(text: str | bytes) -> int:
    """The deepest nesting of ``[``/``{`` in JSON ``text``, ignoring brackets inside
    strings. Doesn't validate the JSON; linear time, no recursion."""
    if isinstance(text, str):
        brackets = _STRING_TEXT.sub("", text)
        # drop every character but brackets (non-ASCII can't be one)
        kept = brackets.encode("ascii", "ignore").translate(None, _DELETE_BYTES)
    else:
        kept = _STRING_BYTES.sub(b"", text).translate(None, _DELETE_BYTES)
    if not kept:
        return 0
    return max(0, max(accumulate(1 if c in _OPEN else -1 for c in kept)))


def depth_over(text: str | bytes, limit: int) -> int | None:
    """The nesting depth of JSON ``text`` if it is deeper than ``limit``, else None.
    Counting brackets first (fast, in C) skips the scan for most text."""
    if isinstance(text, str):
        opens = text.count("[") + text.count("{")
    else:
        opens = text.count(b"[") + text.count(b"{")
    if opens <= limit:
        return None
    depth = text_depth(text)
    return depth if depth > limit else None


def loads(text: str | bytes, *, max_depth: int = MAX_DEPTH) -> Any:
    """``json.loads``, refusing text nested deeper than ``max_depth`` with
    :class:`TooDeep` (a ``ValueError``) before parsing."""
    depth = depth_over(text, max_depth)
    if depth is not None:
        raise TooDeep(f"JSON nested {depth} levels deep; the limit is {max_depth}")
    return json.loads(text)


def decode_or_keep(value: Any, *, max_depth: int = MAX_DEPTH) -> Any:
    """A stored JSON string decoded, or the string itself when it isn't JSON, is nested
    deeper than ``max_depth``, or decodes to a lone surrogate (which couldn't be encoded
    again). Non-strings are returned as they are."""
    if not isinstance(value, str):
        return value
    try:
        decoded = loads(value, max_depth=max_depth)
    except ValueError:
        return value
    if may_hold_surrogate_escape(value) and has_lone_surrogate(decoded):
        return value
    return decoded


def value_depth(value: Any, limit: int | None = None) -> int:
    """Nesting depth of a decoded JSON value (iterative). Stops early once deeper than
    ``limit`` (and returns ``limit + 1``)."""
    deepest = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Any = item.values()
        elif isinstance(item, (list, tuple)):
            children = item
        else:
            continue
        depth += 1
        if depth > deepest:
            deepest = depth
            if limit is not None and deepest > limit:
                return limit + 1
        stack.extend((child, depth) for child in children)
    return deepest


def _bad_str(s: str) -> bool:
    try:
        s.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def has_lone_surrogate(value: Any) -> bool:
    """Whether a string, or any key or string inside a decoded JSON value, holds a lone
    UTF-16 surrogate (which can't be encoded as UTF-8). Iterative."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _bad_str(item):
                return True
        elif isinstance(item, dict):
            for k, v in item.items():
                if isinstance(k, str) and _bad_str(k):
                    return True
                stack.append(v)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def may_hold_surrogate_escape(text: str | bytes) -> bool:
    """Cheap pre-check: whether JSON ``text`` has a ``\\uD800``-``\\uDFFF`` escape, the only
    way decoded JSON can hold a lone surrogate (raw ones aren't valid UTF-8)."""
    if isinstance(text, bytes):
        if b"\\u" not in text:
            return False
        text = text.decode("utf-8", "replace")
    return "\\u" in text and _SURROGATE_ESCAPE.search(text) is not None


def dumps_text(value: Any) -> str:
    """``json.dumps(value, ensure_ascii=False)``, but with ``\\u`` escapes when the value
    holds a lone surrogate, so the text is always valid UTF-8 (and decodes to ``value``)."""
    text = json.dumps(value, ensure_ascii=False)
    return json.dumps(value) if _bad_str(text) else text
