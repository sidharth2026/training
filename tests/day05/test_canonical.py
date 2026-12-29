"""A5.1: exactly one way to write a value as bytes, or a refusal that says where."""

import copy
import json
import os
import random
import subprocess
import sys
import unicodedata
from collections import Counter, OrderedDict, UserDict, defaultdict
from collections.abc import Callable, Iterator
from datetime import date
from decimal import Decimal
from enum import IntEnum, IntFlag, StrEnum
from typing import Any

import psycopg
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from training.day05.canonical import NotCanonicalisable, canonical_json, normalise_text

LIMIT = 9007199254740991
TWO_SPELLINGS = {"Zo\u00eb": 41, "Zoe\u0308": 99}


class Grade(IntEnum):
    GOOD = 1


class Right(IntFlag):
    READ = 1


class Name(StrEnum):
    ZOE = "Zo\u00eb"
    ZOE_IN_PARTS = "Zoe\u0308"


class Mark(int):
    def __repr__(self) -> str:
        return "7"

    __str__ = __repr__


class Marks(list[int]):
    pass


class Lonely(str):
    __hash__ = object.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other


class Secretive(dict[str, int]):
    def items(self) -> Any:
        return [member for member in super().items() if member[0] != "mark"]


class Unprintable:
    def __repr__(self) -> str:
        raise RuntimeError("this value cannot be shown")


ForeignName = type("Zo\u00eb", (), {})


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def raw_texts(first: str = "\0") -> st.SearchStrategy[str]:
    assigned = st.characters(min_codepoint=ord(first), exclude_categories=("Cs", "Cn"))
    awkward = st.sampled_from('aeA\u00eb\u0301\u0308\u0323\u030a\u212b"\\/\n\x1f\x7f\u2028\uff61')
    return st.text(assigned | awkward, max_size=6)


def trees(leaves: st.SearchStrategy[Any], keys: st.SearchStrategy[str]) -> st.SearchStrategy[Any]:
    def branches(inner: st.SearchStrategy[Any]) -> st.SearchStrategy[Any]:
        members = st.tuples(keys, inner)
        objects = st.lists(members, max_size=4, unique_by=lambda member: nfc(member[0])).map(dict)
        return st.lists(inner, max_size=4) | objects

    return st.recursive(leaves, branches, max_leaves=12)


def values(texts: st.SearchStrategy[str]) -> st.SearchStrategy[Any]:
    numbers = st.integers(-LIMIT, LIMIT)
    return trees(st.none() | st.booleans() | numbers | texts, texts)


RAW_VALUES = values(raw_texts())
VALUES = values(raw_texts().map(nfc))
VALUES_FOR_JSONB = values(raw_texts(first="\x01").map(nfc))
LOOKALIKE_VALUES = trees(
    st.sampled_from([None, True, False, 0, 1, "", "0", "1", "true", "null", "[]"]),
    st.sampled_from(["", "0", "1", "a"]),
)
AWKWARD_KEYS = st.text(st.sampled_from('.[]"\\$x0_ \n\u00eb\U0001f600'), max_size=4)
ROUTES = st.lists(st.integers(0, 3) | AWKWARD_KEYS, max_size=4)


def with_types(value: Any) -> Any:
    if type(value) is list:
        return list, [with_types(item) for item in value]
    if type(value) is dict:
        return dict, {key: with_types(member) for key, member in value.items()}
    return type(value), value


def reordered(value: Any, order: random.Random) -> Any:
    if isinstance(value, list):
        return [reordered(item, order) for item in value]
    if isinstance(value, dict):
        members = [(key, reordered(member, order)) for key, member in value.items()]
        order.shuffle(members)
        return dict(members)
    return value


def containers(value: Any) -> Iterator[Any]:
    if isinstance(value, list | dict):
        yield value
        for inner in value.values() if isinstance(value, dict) else value:
            yield from containers(inner)


def nested(levels: int, wrap: Callable[[Any], Any], innermost: Any) -> Any:
    for _ in range(levels):
        innermost = wrap(innermost)
    return innermost


def in_a_list(value: Any) -> Any:
    return [value]


def in_an_object(value: Any) -> Any:
    return {"a": value}


def at_the_end_of(route: list[Any], value: Any) -> Any:
    for step in reversed(route):
        value = [0] * step + [value] if isinstance(step, int) else {step: value}
    return value


def list_in_itself(*others: Any) -> Any:
    loop: list[Any] = []
    loop.extend([loop, *others])
    return loop


def object_in_itself() -> Any:
    loop: dict[str, Any] = {}
    loop["a"] = loop
    return loop


def object_in_its_own_list() -> Any:
    loop: dict[str, Any] = {}
    loop["a"] = [loop]
    return loop


def refusal(function: Callable[[Any], object], value: Any) -> NotCanonicalisable:
    with pytest.raises(NotCanonicalisable) as caught:
        function(value)
    error = caught.value
    assert type(error.path) is str
    assert str(error).startswith(f"{error.path}: ")
    assert reason(error).strip()
    assert str(error).isascii()
    return error


def reason(error: NotCanonicalisable) -> str:
    return str(error).removeprefix(f"{error.path}: ")


PLACES: list[tuple[str, Callable[[Any], Any]]] = [
    ("$", lambda bad: bad),
    ("$[0]", lambda bad: [bad]),
    ("$.marks[2]", lambda bad: {"name": "Zo\u00eb", "marks": [41, True, bad, None]}),
    ("$.a.b", lambda bad: {"a": {"b": bad}, "z": 1}),
    ('$["a.b"]', lambda bad: {"a": {"b": 1}, "a.b": bad}),
    ('$[""][1]', lambda bad: {"": [[], bad]}),
    ('$["x[0]"].x[0]', lambda bad: {"x": [1], "x[0]": {"x": [bad]}}),
    ("$.B_9.0._", lambda bad: {"B_9": {"0": {"_": bad}}}),
    ('$["Zo\\u00eb"]["\\ud83d\\ude00"]', lambda bad: {"Zo\u00eb": {"\U0001f600": bad}}),
    ('$["a\\n"]["\\"\\\\"]["\\u001f"]', lambda bad: {"a\n": {'"\\': {"\x1f": bad}}}),
    ('$["\\u00b2"]["a b"]["-"]', lambda bad: {"\u00b2": {"a b": {"-": bad}}}),
]
everywhere = pytest.mark.parametrize(("path", "place"), PLACES, ids=[path for path, _ in PLACES])
both_functions = pytest.mark.parametrize("function", [canonical_json, normalise_text])


@given(VALUES)
def test_parsing_the_output_gives_back_the_input(value: Any) -> None:
    assert with_types(json.loads(canonical_json(value))) == with_types(value)


@given(VALUES, st.randoms())
def test_key_order_never_changes_the_output(value: Any, order: random.Random) -> None:
    assert canonical_json(reordered(value, order)) == canonical_json(value)


@given(st.lists(LOOKALIKE_VALUES, min_size=2, max_size=6))
def test_different_values_give_different_bytes(candidates: list[Any]) -> None:
    for one in candidates:
        for other in candidates:
            same_bytes = canonical_json(one) == canonical_json(other)
            assert same_bytes == (with_types(one) == with_types(other))


@given(VALUES)
def test_writing_the_parsed_output_again_gives_the_same_bytes(value: Any) -> None:
    written = canonical_json(value)
    assert canonical_json(json.loads(written)) == written


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, b"null"),
        (True, b"true"),
        (False, b"false"),
        (0, b"0"),
        (-7, b"-7"),
        (LIMIT, b"9007199254740991"),
        (-LIMIT, b"-9007199254740991"),
        ("", b'""'),
        ([], b"[]"),
        ({}, b"{}"),
        ([3, 1, [2, []], {}], b"[3,1,[2,[]],{}]"),
        ({"name": "Zo\u00eb", "marks": [41, None]}, b'{"marks":[41,null],"name":"Zo\xc3\xab"}'),
        (
            {"b": 1, "aa": 2, "a": 3, "B": 4, "": 5, "_": 6, "10": 7, "9": 8},
            b'{"":5,"10":7,"9":8,"B":4,"_":6,"a":3,"aa":2,"b":1}',
        ),
        (
            {"\U0001f600": 1, "\uff61": 2, "\u00eb": 3, "z": 4},
            b'{"z":4,"\xc3\xab":3,"\xef\xbd\xa1":2,"\xf0\x9f\x98\x80":1}',
        ),
        ({'"\\\n': {"\0": 1}}, b'{"\\"\\\\\\n":{"\\u0000":1}}'),
        (
            "\x00\x01\x02\x03\x04\x05\x06\x07",
            rb'"\u0000\u0001\u0002\u0003\u0004\u0005\u0006\u0007"',
        ),
        ("\x08\x09\x0a\x0b\x0c\x0d\x0e\x0f", rb'"\b\t\n\u000b\f\r\u000e\u000f"'),
        (
            "\x10\x11\x12\x13\x14\x15\x16\x17",
            rb'"\u0010\u0011\u0012\u0013\u0014\u0015\u0016\u0017"',
        ),
        (
            "\x18\x19\x1a\x1b\x1c\x1d\x1e\x1f",
            rb'"\u0018\u0019\u001a\u001b\u001c\u001d\u001e\u001f"',
        ),
        ("\"\\/'<&", b'"\\"\\\\/\'<&"'),
        ("\x7f\x80\u2028\u2029", b'"\x7f\xc2\x80\xe2\x80\xa8\xe2\x80\xa9"'),
        ("\ufeff\u00ad\ue000", b'"\xef\xbb\xbf\xc2\xad\xee\x80\x80"'),
        ("\ufb01 \u00bd \u0301", b'"\xef\xac\x81 \xc2\xbd \xcc\x81"'),
        (nested(64, in_a_list, 1), b"[" * 64 + b"1" + b"]" * 64),
    ],
)
def test_the_exact_bytes_of_known_values(value: Any, expected: bytes) -> None:
    written = canonical_json(value)
    assert type(written) is bytes
    assert written == expected


def test_true_is_not_one() -> None:
    assert canonical_json([True, 1, False, 0]) == b"[true,1,false,0]"
    assert canonical_json({"a": True}) == b'{"a":true}'
    assert canonical_json({"a": 1}) == b'{"a":1}'
    assert with_types(normalise_text([True, 1, False, 0])) == with_types([True, 1, False, 0])


@everywhere
@pytest.mark.parametrize("number", [1.0, 0.0, -0.0, 0.1, 1e300, float("nan"), float("-inf")])
def test_floats_are_refused_with_their_path(
    number: float, path: str, place: Callable[[Any], Any]
) -> None:
    assert refusal(canonical_json, place(number)).path == path


@everywhere
@pytest.mark.parametrize("key", [1, 1.5, True, b"a", (1, 2), date(2026, 12, 29)])
def test_keys_that_are_not_text_are_refused_with_their_path(
    key: Any, path: str, place: Callable[[Any], Any]
) -> None:
    for bad in ({key: 1}, {"a": 1, key: 1}, {key: 1, "a": 1}):
        error = refusal(canonical_json, place(bad))
        assert error.path == path
        assert type(key).__name__ in reason(error)
    assert refusal(canonical_json, place({"a": 1, None: 1})).path == path


@everywhere
@pytest.mark.parametrize(
    "value",
    [
        (1, 2),
        {1},
        frozenset(),
        b"a",
        bytearray(b"a"),
        date(2026, 12, 29),
        Decimal(1),
        1j,
        range(2),
        UserDict(a=1),
        {"a": 1}.items(),
        int,
        object(),
    ],
    ids=lambda value: type(value).__name__,
)
def test_unsupported_types_are_refused_with_their_path(
    value: Any, path: str, place: Callable[[Any], Any]
) -> None:
    assert refusal(canonical_json, place(value)).path == path


@pytest.mark.parametrize(
    ("function", "bad", "spelling"),
    [(canonical_json, 1.0, "\u00eb"), (normalise_text, TWO_SPELLINGS, "e\u0308")],
)
@given(routes=st.lists(ROUTES, min_size=2, max_size=6, unique_by=repr))
def test_no_two_places_have_the_same_path(
    function: Callable[[Any], object], bad: Any, spelling: str, routes: list[list[Any]]
) -> None:
    lookalikes: list[list[Any]] = [
        ["a", "b"],
        ["a.b"],
        ['a"]["b'],
        ["a", 0],
        ["a[0]"],
        ["a", "0"],
        ["a", ""],
        ["a."],
        ["a"],
        ["a\n"],
        ['"a"'],
        [spelling],
        ["\\u00eb"],
        ["e\\u0308"],
    ]
    for places in (lookalikes, routes):
        paths = {refusal(function, at_the_end_of(route, bad)).path for route in places}
        assert len(paths) == len(places)


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ({"b": 1.0, "a": 1.0}, "$.a"),
        ({"a": 1.0, "B": 1.0}, "$.B"),
        ({"a": 1.0, "": 1.0}, '$[""]'),
        ({"\U0001f600": 1.0, "\uff61": 1.0}, '$["\\uff61"]'),
        ({"a": 1.0, 5: 1}, "$"),
        ({"a": 1.0, "e\u0301": 1}, "$"),
        ({"a": 1.0, "\ud800": 1}, "$"),
        ({"a": 1.0, "\uffff": 1}, "$"),
        ({"a": 1.0, Name.ZOE: 1}, "$"),
        ({"b": 1.0, "a": {"x": 1.0, 5: 1}}, "$.a"),
        ({"b": 1.0, "a": {"z": 1.0, "y": [0, 1.0]}}, "$.a.y[1]"),
        ({"b": {5: 1}, "a": [[[1.0]]]}, "$.a[0][0][0]"),
        ([[0, [1.0]], 1.0], "$[0][1][0]"),
        ([1.0, {5: 1}], "$[0]"),
        ([(1.0,), 1.0], "$[0]"),
        ([OrderedDict(a=1.0), 1.0], "$[0]"),
        ([10**16, 1.0], "$[0]"),
        ([0, "e\u0301", 1.0], "$[1]"),
        (list_in_itself(1.0), "$" + "[0]" * 64),
        ([1.0, list_in_itself()], "$[0]"),
        (nested(64, in_a_list, [1.0]), "$" + "[0]" * 64),
        (nested(64, in_an_object, {5: 1.0}), "$" + ".a" * 64),
    ],
)
def test_the_first_problem_in_writing_order_is_reported(value: Any, path: str) -> None:
    assert refusal(canonical_json, value).path == path


@pytest.mark.parametrize(
    ("function", "value"),
    [
        pytest.param(canonical_json, 10**5000, id="number of 5001 digits"),
        pytest.param(canonical_json, {10**5000: 1}, id="key of 5001 digits"),
        pytest.param(canonical_json, Unprintable(), id="value without a repr"),
        pytest.param(canonical_json, {Unprintable(): 1}, id="key without a repr"),
        pytest.param(canonical_json, ForeignName(), id="type with a foreign name"),
        pytest.param(canonical_json, {ForeignName(): 1}, id="key type with a foreign name"),
        pytest.param(canonical_json, "\ud800", id="surrogate"),
        pytest.param(canonical_json, {"\ud800": 1}, id="surrogate in a key"),
        pytest.param(canonical_json, {"\n\0e\u0301": 1}, id="control characters in a key"),
        pytest.param(
            canonical_json, {"a\n": {"\u2028\0": 1.0}}, id="control characters on the way"
        ),
        pytest.param(canonical_json, list_in_itself(), id="list in itself"),
        pytest.param(normalise_text, {"\ud800\n": TWO_SPELLINGS}, id="surrogate on the way"),
        pytest.param(
            normalise_text, {"e\u0301\ud800": 1, "\u00e9\ud800": 2}, id="equal surrogates"
        ),
        pytest.param(
            normalise_text, {10**5000: TWO_SPELLINGS}, id="number of 5001 digits on the way"
        ),
        pytest.param(normalise_text, {Unprintable(): TWO_SPELLINGS}, id="no repr on the way"),
        pytest.param(normalise_text, object_in_itself(), id="object in itself"),
    ],
)
def test_the_error_can_always_be_printed(function: Callable[[Any], object], value: Any) -> None:
    message = str(refusal(function, value))
    assert message.isascii()
    assert message.isprintable()


@pytest.mark.parametrize(
    "value",
    [
        4711.25,
        4711 * 10**20,
        "4711 e\u0301",
        "4711 \ud800",
        "4711 \uffff",
        b"4711",
        (4711,),
        Decimal(4711),
        date(4711, 1, 1),
        Lonely("4711"),
        Marks([4711]),
        OrderedDict(a=4711),
        {4711: 1},
        {(4711,): 1},
        {"e\u0301": 4711},
    ],
    ids=lambda value: type(value).__name__,
)
def test_the_error_never_quotes_a_value(value: Any) -> None:
    assert "4711" not in str(refusal(canonical_json, value))


@everywhere
@pytest.mark.parametrize(
    "number",
    [
        LIMIT + 1,
        -LIMIT - 1,
        LIMIT + 2,
        -LIMIT - 2,
        2**64,
        pytest.param(10**5000, id="5001 digits"),
        pytest.param(-(10**5000), id="minus 5001 digits"),
    ],
)
def test_integers_that_not_every_checker_can_read_are_refused(
    number: int, path: str, place: Callable[[Any], Any]
) -> None:
    assert refusal(canonical_json, place(number)).path == path
    canonical_json(place(LIMIT))
    canonical_json(place(-LIMIT))


def check_that_text_is_refused(
    text: str, as_json: str, path: str, place: Callable[[Any], Any]
) -> None:
    assert refusal(canonical_json, place(text)).path == path
    for bad in ({text: 1}, {"a": 1, text: 1, "z": 1}):
        error = refusal(canonical_json, place(bad))
        assert error.path == path
        assert as_json in reason(error)


@everywhere
@pytest.mark.parametrize(
    ("text", "as_json"),
    [
        ("Zoe\u0308", r'"Zoe\u0308"'),
        ("\u212b", r'"\u212b"'),
        ("\u0958", r'"\u0958"'),
        ("\ufa10", r'"\ufa10"'),
        ("q\u0307\u0323", r'"q\u0307\u0323"'),
        ("\u1100\u1161", r'"\u1100\u1161"'),
        ('"\ne\u0301', r'"\"\ne\u0301"'),
    ],
)
def test_text_that_is_not_normalised_is_refused_with_its_path(
    text: str, as_json: str, path: str, place: Callable[[Any], Any]
) -> None:
    check_that_text_is_refused(text, as_json, path, place)


@everywhere
@pytest.mark.parametrize(
    ("text", "as_json"),
    [
        ("\ud800", r'"\ud800"'),
        ("a\udfff", r'"a\udfff"'),
        ("\ud83d\ude00", r'"\ud83d\ude00"'),
        ("\ude00\ud83d", r'"\ude00\ud83d"'),
    ],
)
def test_surrogates_are_refused_with_their_path(
    text: str, as_json: str, path: str, place: Callable[[Any], Any]
) -> None:
    check_that_text_is_refused(text, as_json, path, place)


@everywhere
@pytest.mark.parametrize(
    ("text", "as_json"),
    [
        ("\uffff", r'"\uffff"'),
        ("a\ufdd0", r'"a\ufdd0"'),
        ("\u0378b", r'"\u0378b"'),
        ("\U0010ffff", r'"\udbff\udfff"'),
        ("\U000105d2\u0307", r'"\ud801\uddd2\u0307"'),
    ],
)
def test_unassigned_characters_are_refused_with_their_path(
    text: str, as_json: str, path: str, place: Callable[[Any], Any]
) -> None:
    check_that_text_is_refused(text, as_json, path, place)


@everywhere
@pytest.mark.parametrize(
    "value",
    [
        Grade.GOOD,
        Right.READ,
        Name.ZOE,
        Mark(3),
        Marks([1]),
        Marks(),
        Lonely("mark"),
        OrderedDict(a=1),
        OrderedDict[str, int](),
        Counter("a"),
        defaultdict(int, a=1),
        Secretive(mark=41, name=1),
        {Name.ZOE: 1},
        {"a": 1, Lonely("b"): 1},
        {Lonely("mark"): 41, "mark": 99},
    ],
    ids=lambda value: type(value).__name__,
)
def test_subclasses_of_accepted_types_are_refused_with_their_path(
    value: Any, path: str, place: Callable[[Any], Any]
) -> None:
    assert refusal(canonical_json, place(value)).path == path


@both_functions
@pytest.mark.parametrize(("step", "wrap"), [("[0]", in_a_list), (".a", in_an_object)])
def test_a_value_nested_too_deeply_or_in_itself_is_refused(
    function: Callable[[Any], object], step: str, wrap: Callable[[Any], Any]
) -> None:
    too_deep = "$" + step * 64
    for innermost in ([], {}, [1], {"a": "x"}):
        function(nested(63, wrap, innermost))
        assert refusal(function, nested(64, wrap, innermost)).path == too_deep
    function([nested(63, wrap, 1)] * 70)
    assert refusal(function, nested(100_000, wrap, 1)).path == too_deep
    assert refusal(function, list_in_itself()).path == "$" + "[0]" * 64
    assert refusal(function, object_in_itself()).path == "$" + ".a" * 64
    assert refusal(function, object_in_its_own_list()).path == "$" + ".a[0]" * 32


def test_two_spellings_of_zoe_give_the_same_bytes_after_normalising() -> None:
    for spelling in ("Zo\u00eb", "Zoe\u0308"):
        assert canonical_json(normalise_text(spelling)) == b'"Zo\xc3\xab"'
        record: Any = {"names": [spelling], spelling: 41}
        expected = b'{"Zo\xc3\xab":41,"names":["Zo\xc3\xab"]}'
        assert canonical_json(normalise_text(record)) == expected


def test_normalising_reaches_every_text_and_key() -> None:
    raw: Any = {
        "Zoe\u0308": ["e\u0301", ["e\u0301", {"e\u0301": "e\u0301"}], 1, True, None],
        "a": {"b": {"e\u0301": ["\u212b"]}, "\ufa10": "q\u0307\u0323"},
        " E\u0301 ": " \ufb01 \u0378 E\u0301\ud800\n",
    }
    normal = {
        "Zo\u00eb": ["\u00e9", ["\u00e9", {"\u00e9": "\u00e9"}], 1, True, None],
        "a": {"b": {"\u00e9": ["\u00c5"]}, "\u585a": "q\u0323\u0307"},
        " \u00c9 ": " \ufb01 \u0378 \u00c9\ud800\n",
    }
    assert with_types(normalise_text(raw)) == with_types(normal)
    assert with_types(normalise_text([raw])) == with_types([normal])
    assert normalise_text("e\u0301") == "\u00e9"


@given(RAW_VALUES)
def test_a_normalised_value_can_be_written_and_normalised_again_without_change(raw: Any) -> None:
    normal = normalise_text(raw)
    canonical_json(normal)
    assert with_types(normalise_text(normal)) == with_types(normal)


def test_what_is_not_text_a_list_or_an_object_comes_back_as_it_is() -> None:
    others: list[Any] = [
        1.5,
        10**5000,
        ("e\u0301",),
        b"e",
        Name.ZOE_IN_PARTS,
        Lonely("e\u0301"),
        OrderedDict({"e\u0301": 1}),
        Unprintable(),
    ]
    normal: Any = normalise_text([*others, {"others": others}])
    for came_back in (normal[:-1], normal[-1]["others"]):
        assert len(came_back) == len(others)
        assert all(one is other for one, other in zip(came_back, others, strict=True))
    keys: Any = {1: 1, None: 2, ("e\u0301",): 3, Name.ZOE_IN_PARTS: "e\u0301", "e\u0301": 5}
    normal_keys: Any = normalise_text(keys)
    assert len(normal_keys) == len(keys)
    assert {(type(key), key, value) for key, value in normal_keys.items()} == {
        (int, 1, 1),
        (type(None), None, 2),
        (tuple, ("e\u0301",), 3),
        (Name, Name.ZOE_IN_PARTS, "\u00e9"),
        (str, "\u00e9", 5),
    }


@pytest.mark.parametrize(
    ("value", "path", "key"),
    [
        (TWO_SPELLINGS, "$", r'"Zo\u00eb"'),
        ({"Zoe\u0308": 99, "Zo\u00eb": 41}, "$", r'"Zo\u00eb"'),
        ({"Zoe\u0308": 41, "a": 1, "Zo\u00eb": 41}, "$", r'"Zo\u00eb"'),
        ({"A\u030a": 1, "\u212b": 1}, "$", r'"\u00c5"'),
        ({Name.ZOE: 41, "Zoe\u0308": 99}, "$", r'"Zo\u00eb"'),
        ({"Zoe\u0308": 99, Name.ZOE: 41}, "$", r'"Zo\u00eb"'),
        ([0, {"marks": TWO_SPELLINGS}], "$[1].marks", r'"Zo\u00eb"'),
        ({"Zoe\u0308": [TWO_SPELLINGS]}, r'$["Zoe\u0308"][0]', r'"Zo\u00eb"'),
        ({"a": {"\u212b": 1, "\u00c5": 2}, **TWO_SPELLINGS}, "$", r'"Zo\u00eb"'),
        ({"a": list_in_itself(), **TWO_SPELLINGS}, "$", r'"Zo\u00eb"'),
    ],
)
def test_two_keys_that_become_the_same_are_refused(value: Any, path: str, key: str) -> None:
    error = refusal(normalise_text, value)
    assert error.path == path
    assert key in reason(error)


@given(RAW_VALUES)
def test_normalising_does_not_change_the_value_it_was_given(raw: Any) -> None:
    for given_value in (raw, normalise_text(raw)):
        before = copy.deepcopy(given_value)
        result = normalise_text(given_value)
        assert repr(given_value) == repr(before)
        old = {id(container) for container in containers(given_value)}
        assert not any(id(container) in old for container in containers(result))


def test_another_process_with_another_locale_writes_the_same_bytes() -> None:
    script = (
        "import sys; from training.day05.canonical import canonical_json;"
        r"sys.stdout.buffer.write(canonical_json({'b': 'Zo\u00eb', 'c': 1, 'a': '\U0001f600'}))"
    )
    for seed in ("1", "2"):
        environment = os.environ | {"PYTHONHASHSEED": seed, "LC_ALL": "C", "PYTHONUTF8": "0"}
        run = subprocess.run(
            [sys.executable, "-c", script], env=environment, capture_output=True, check=True
        )
        assert run.stdout == b'{"a":"\xf0\x9f\x98\x80","b":"Zo\xc3\xab","c":1}'


def test_a_value_from_jsonb_gives_the_same_bytes() -> None:
    dsn = os.environ.get("TRAINING_DSN")
    if not dsn:
        pytest.fail("TRAINING_DSN is not set")

    with psycopg.connect(dsn, autocommit=True) as conn:

        def through_jsonb(written: bytes) -> Any:
            row = conn.execute("SELECT %s::jsonb", (written.decode(),)).fetchone()
            assert row is not None
            return row[0]

        @settings(deadline=None)
        @given(VALUES_FOR_JSONB)
        def check(value: Any) -> None:
            written = canonical_json(value)
            assert canonical_json(through_jsonb(written)) == written

        check()
        with_nul: list[Any] = ["\0", {"\0": 1}, ["a\0b"]]
        for refused_by_jsonb in with_nul:
            with pytest.raises(psycopg.errors.UntranslatableCharacter):
                through_jsonb(canonical_json(refused_by_jsonb))
