"""agentflight.jsonsafe: nesting depth and lone surrogates, checked without recursion."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentflight import jsonsafe


def nested(depth: int, leaf: Any = 1) -> Any:
    value = leaf
    for i in range(depth):
        value = [value] if i % 2 else {"k": value}
    return value


@pytest.mark.parametrize(
    ("text", "depth"),
    [
        ("1", 0),
        ('"[[[["', 0),
        ("[]", 1),
        ('[{"a": [1, 2]}, []]', 3),
        (r'["\"[[[", {"x": "]]]"}]', 2),
        (r'"\\"', 0),
        ("[" * 200_000, 200_000),
    ],
)
def test_text_depth(text: str, depth: int) -> None:
    assert jsonsafe.text_depth(text) == depth
    assert jsonsafe.text_depth(text.encode()) == depth


def test_text_depth_matches_the_parsed_value() -> None:
    for depth in (1, 2, 50, 100, 101, 300):  # json.dumps recurses per level
        value = nested(depth, leaf="[{x}]")
        text = json.dumps(value)
        assert jsonsafe.text_depth(text) == depth
        assert jsonsafe.value_depth(value, 10_000) == depth


def test_loads_refuses_too_deep_text_before_parsing() -> None:
    assert jsonsafe.loads(json.dumps(nested(100))) == nested(100)
    for text in (json.dumps(nested(101)), "[" * 200_000, "[" * 1_500 + "1" + "]" * 1_500):
        with pytest.raises(jsonsafe.TooDeep, match="the limit is 100") as info:
            jsonsafe.loads(text)
        assert isinstance(info.value, ValueError)  # handled like invalid JSON


def test_value_depth_is_iterative_and_stops_early() -> None:
    deep = nested(100_000)  # json.dumps or a recursive walk would hit RecursionError
    assert jsonsafe.value_depth(deep, 100) == 101  # stops just past the limit
    assert jsonsafe.value_depth("text", 100) == 0
    assert jsonsafe.value_depth({}, 100) == 1


def test_has_lone_surrogate() -> None:
    assert jsonsafe.has_lone_surrogate("\ud800")
    assert jsonsafe.has_lone_surrogate({"ok": ["x", {"y": "a\udfffb"}]})
    assert jsonsafe.has_lone_surrogate({"\udc00": 1})  # a key
    assert not jsonsafe.has_lone_surrogate({"ok": ["😀", "\U0010ffff", 1, None]})
    assert not jsonsafe.has_lone_surrogate(json.loads(r'"\ud83d\ude00"'))  # a valid pair
    assert jsonsafe.has_lone_surrogate(nested(100_000, leaf="\ud800"))  # no recursion


def test_may_hold_surrogate_escape() -> None:
    assert jsonsafe.may_hold_surrogate_escape(r'{"a": "\ud800"}')
    assert jsonsafe.may_hold_surrogate_escape(r'"\uDFFF"')
    assert not jsonsafe.may_hold_surrogate_escape(r'"\u00e9 \ue000"')


def test_decode_or_keep() -> None:
    assert jsonsafe.decode_or_keep('{"a": [1]}') == {"a": [1]}
    assert jsonsafe.decode_or_keep("not json") == "not json"
    assert jsonsafe.decode_or_keep(5) == 5
    for kept in (r'"\ud800"', r'{"a": "x\udc00"}', json.dumps(nested(101)), "[" * 200_000):
        assert jsonsafe.decode_or_keep(kept) == kept
    assert jsonsafe.decode_or_keep(r'"\ud83d\ude00"') == "😀"


def test_dumps_text_never_emits_a_lone_surrogate() -> None:
    assert jsonsafe.dumps_text({"a": "é"}) == '{"a": "é"}'
    out = jsonsafe.dumps_text({"a": "\ud800"})
    assert out == r'{"a": "\ud800"}'
    out.encode("utf-8")  # encodable
