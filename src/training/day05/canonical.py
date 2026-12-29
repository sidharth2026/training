"""A5.1 · One agreed way to write a value as bytes."""

import json
import re
import unicodedata
from typing import Final

type JsonValue = bool | int | str | list[JsonValue] | dict[str, JsonValue] | None

MAX_LEVELS: Final = 64
MAX_INTEGER: Final = 2**53 - 1

_PLAIN_KEY = re.compile(r"[A-Za-z0-9_]+")


class NotCanonicalisable(TypeError):
    def __init__(self, path: str, reason: str) -> None:
        super().__init__(f"{path}: {reason}")
        self.path = path


def canonical_json(value: JsonValue) -> bytes:
    _check(value, "$", 1)
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return text.encode("utf-8")


def normalise_text(value: JsonValue) -> JsonValue:
    return _normalise(value, "$", 1)


def _check(value: object, path: str, level: int) -> None:
    if value is None or type(value) is bool:
        return
    if type(value) is int:
        if abs(value) > MAX_INTEGER:
            raise NotCanonicalisable(path, "an integer beyond 2^53 - 1; send it as text")
    elif type(value) is str:
        if problem := _problem_in(value):
            raise NotCanonicalisable(path, f"text {problem}")
    elif type(value) is list:
        _check_level(path, level)
        for index, item in enumerate(value):
            _check(item, f"{path}[{index}]", level + 1)
    elif type(value) is dict:
        _check_level(path, level)
        for key in value:
            if type(key) is not str:
                raise NotCanonicalisable(path, f"a key must be text, not {_type_of(key)}")
            if problem := _problem_in(key):
                raise NotCanonicalisable(path, f"key {json.dumps(key)} {problem}")
        for key in sorted(value):
            _check(value[key], _member(path, key), level + 1)
    else:
        raise NotCanonicalisable(path, f"{_type_of(value)} is not a JSON value")


def _normalise(value: JsonValue, path: str, level: int) -> JsonValue:
    if type(value) is str:
        return unicodedata.normalize("NFC", value)
    if type(value) is list:
        _check_level(path, level)
        return [_normalise(item, f"{path}[{n}]", level + 1) for n, item in enumerate(value)]
    if type(value) is dict:
        _check_level(path, level)
        normalised: dict[str, str] = {}
        for key in value:
            new_key = unicodedata.normalize("NFC", key) if type(key) is str else key
            if new_key in normalised:
                raise NotCanonicalisable(path, f"two keys become {json.dumps(new_key)}")
            normalised[new_key] = key
        return {
            new_key: _normalise(value[key], _member(path, key), level + 1)
            for new_key, key in normalised.items()
        }
    return value


def _check_level(path: str, level: int) -> None:
    if level > MAX_LEVELS:
        raise NotCanonicalisable(path, f"more than {MAX_LEVELS} levels of lists and objects")


def _problem_in(text: str) -> str | None:
    if text.isascii():
        return None
    categories = {unicodedata.category(character) for character in text}
    if "Cs" in categories:
        return "has a surrogate"
    if "Cn" in categories:
        return "has a character that Unicode has not assigned"
    if not unicodedata.is_normalized("NFC", text):
        return "is not in NFC"
    return None


def _member(path: str, key: object) -> str:
    if type(key) is not str:
        return f"{path}[{_type_of(key)}]"
    if _PLAIN_KEY.fullmatch(key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key)}]"


def _type_of(value: object) -> str:
    return ascii(type(value).__name__)
