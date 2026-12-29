"""A5.4: tests of the export and of both verifiers, written from the brief and the page."""

import ast
import hashlib
import importlib.util
import io
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import IO, Any

import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given, note, settings
from hypothesis import strategies as st
from psycopg import errors, sql
from psycopg.pq import TransactionStatus

from tests.day05.test_anchors import (
    KEYS_THAT_ACCEPT_ANYTHING,
    fingerprint,
    store,
    with_the_order_added,
)
from tests.day05.test_canonical import VALUES_FOR_JSONB, nested, nfc, raw_texts
from tests.day05.test_register import (
    PAYLOAD,
    UNASSIGNED,
    ZOE,
    ZOE_IN_PARTS,
    add_by_hand,
    clear,
    interrupt,
    marks,
)
from training.day02.transactions import Conn
from training.day05.anchors import Anchor, Signer, anchor_all
from training.day05.export import CannotExport, export_register, export_to_file
from training.day05.register import Head, append

type Key = Ed25519PrivateKey
type Edit = Callable[[bytes], bytes]

FOLDER = Path(__file__).parents[2] / "src" / "training" / "day05"
OURS = FOLDER / "verify_register.py"
SECOND = FOLDER / "second_verifier.py"
BOTH = [pytest.param(OURS, id="ours"), pytest.param(SECOND, id="second")]

VERIFIED, BROKEN, COULD_NOT_CHECK = 0, 1, 2
TIME_LIMIT = 30.0
TIME_TO_FIND_THE_SMALLEST_FILE = 120.0
PATIENCE = 5.0
MEGABYTE = 2**20

FIRST_LINE = b"register-export 1\n"
ZEROS = "0" * 64
AT = "2026-12-29T10:00:00Z"
LATER = "2026-12-29T11:00:00Z"
LARGEST = 2**53 - 1
FIRST_MARKS = (41, 52, 63, 74, 85)

PLAIN_NAME = r"[A-Za-z0-9_-]+"
NAME = rf'(?:{PLAIN_NAME}|"(?:[^"\\]|\\.)*")'
FORMS = {
    VERIFIED: re.compile(rf"verified {NAME}: [0-9]+ entries, [0-9]+ anchored"),
    BROKEN: re.compile(rf"broken(?: {NAME}, entry|, line) [0-9]+: \S.*"),
    COULD_NOT_CHECK: re.compile(rf"could not check(?: {NAME})?: \S.*"),
}


@pytest.fixture(autouse=True)
def nothing_hangs() -> Iterator[None]:
    def give_up(*_: object) -> None:
        pytest.fail(f"the test was not done after {TIME_LIMIT} s")

    earlier = signal.signal(signal.SIGALRM, give_up)
    signal.setitimer(signal.ITIMER_REAL, TIME_LIMIT, PATIENCE)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, earlier)


@pytest.fixture
def key() -> Key:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def other_key() -> Key:
    return Ed25519PrivateKey.generate()


@dataclass(frozen=True)
class Answer:
    code: int
    printed: str

    @property
    def lines(self) -> list[str]:
        return self.printed.split("\n")[:-1]

    def names(self, *places: str) -> bool:
        broken = [line for line in self.lines if line.startswith("broken")]
        expected = [f"broken{place}: " for place in places]
        return len(broken) == len(expected) and all(
            any(line.startswith(beginning) for line in broken) for beginning in expected
        )


@cache
def main_of(path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(f"alone_{path.stem}", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module.__name__] = module
    spec.loader.exec_module(module)
    return module.main


def public(key: Key) -> str:
    return key.public_key().public_bytes_raw().hex()


def key_id(key: Key) -> str:
    return fingerprint(key.public_key())


@dataclass(frozen=True)
class Verifier:
    path: Path
    folder: Path

    @property
    def is_ours(self) -> bool:
        return self.path == OURS

    def run(self, *arguments: str) -> Answer:
        main = main_of(self.path)
        printed, complaints = (io.TextIOWrapper(io.BytesIO(), "utf-8") for _ in range(2))
        with redirect_stdout(printed), redirect_stderr(complaints):
            try:
                code = main(list(arguments))
            except SystemExit as error:
                raise AssertionError(f"main ended the process with {error.code!r}") from error
        for stream in (printed, complaints):
            stream.flush()
            stream.seek(0)
        assert "Traceback" not in complaints.read()
        assert isinstance(code, int)
        assert code in (VERIFIED, BROKEN, COULD_NOT_CHECK)
        answer = Answer(code, printed.read())
        if self.is_ours:
            assert_has_the_right_form(answer)
        return answer

    def check(self, data: bytes, *keys: Key, earlier: Iterable[bytes] = ()) -> Answer:
        file = self.folder / "register"
        file.write_bytes(data)
        arguments = [str(file)]
        for key in keys:
            arguments += ["--key", public(key)]
        for number, content in enumerate(earlier):
            file = self.folder / f"earlier-{number}"
            file.write_bytes(content)
            arguments += ["--earlier", str(file)]
        return self.run(*arguments)

    def code(self, data: bytes, *keys: Key, earlier: Iterable[bytes] = ()) -> int:
        return self.check(data, *keys, earlier=earlier).code


@pytest.fixture(params=BOTH)
def verifier(request: pytest.FixtureRequest, tmp_path: Path) -> Verifier:
    return Verifier(request.param, tmp_path)


@pytest.fixture
def ours(tmp_path: Path) -> Verifier:
    return Verifier(OURS, tmp_path)


def assert_has_the_right_form(answer: Answer) -> None:
    assert re.fullmatch(r"(?:[ -\x7f]+\n)+", answer.printed), answer.printed
    kinds = {code for line in answer.lines for code, form in FORMS.items() if form.fullmatch(line)}
    assert all(any(form.fullmatch(line) for form in FORMS.values()) for line in answer.lines)
    assert answer.code in kinds
    if answer.code != BROKEN:
        assert kinds == {answer.code}
    assert VERIFIED not in kinds - {answer.code}
    for line in answer.lines:
        if quoted := re.match(r'(?:verified|broken|could not check) ("(?:[^"\\]|\\.)*")', line):
            assert not re.fullmatch(PLAIN_NAME, json.loads(quoted[1]))


def text(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def entry(stream: str, seq: int, prev: str, payload: str) -> bytes:
    written = f'{{"payload":{payload},"prev":"{prev}","seq":{seq},"stream":{text(stream)}}}'
    return written.encode()


def hash_of(written: bytes) -> str:
    return hashlib.sha256(b"entry\0" + written).hexdigest()


def entry_line(written: bytes, given_hash: str | None = None) -> bytes:
    return f"entry {given_hash or hash_of(written)} ".encode() + written + b"\n"


def hash_in(line: bytes) -> str:
    return line.split(b" ")[1].decode()


def continued(lines: Sequence[bytes], stream: str, payloads: Iterable[str]) -> list[bytes]:
    result = list(lines)
    for payload in payloads:
        prev = hash_in(result[-1]) if result else ZEROS
        result.append(entry_line(entry(stream, len(result) + 1, prev, payload)))
    return result


def chain(stream: str, payloads: Iterable[str]) -> list[bytes]:
    return continued([], stream, payloads)


def statement(stream: str, seq: int, head: str, at: str = AT) -> bytes:
    return text({"stream": stream, "seq": seq, "head": head, "at": at}).encode()


def signature(key: Key, written: bytes) -> str:
    return key.sign(b"anchor\0" + written).hex()


def anchor_line(key: Key, written: bytes, given_id: str | None = None) -> bytes:
    beginning = f"anchor {given_id or key_id(key)} {signature(key, written)} "
    return beginning.encode() + written + b"\n"


def anchors_of(
    key: Key, lines: Sequence[bytes], *numbers: int, stream: str = "10A", at: str = AT
) -> list[bytes]:
    return [
        anchor_line(key, statement(stream, number, hash_in(lines[number - 1]), at))
        for number in numbers
    ]


def end_line(entries: object, anchors: object) -> bytes:
    return f"end {entries} {anchors}\n".encode()


def export_of(entries: Sequence[bytes], anchors: Sequence[bytes]) -> bytes:
    end = end_line(len(entries), len(anchors))
    return b"".join([FIRST_LINE, *entries, *anchors, end])


def replaced(data: bytes, old: bytes, new: bytes) -> bytes:
    assert data.count(old) == 1
    return data.replace(old, new)


FIRST_CLASS = chain("10A", marks(*FIRST_MARKS))
SECOND_CLASS = chain("10B", marks(96, 7))
CHANGED_CLASS = chain("10A", marks(41, 59, 63, 74, 85))


def both_classes(key: Key, first: Sequence[bytes], *, signed: Sequence[bytes] = ()) -> bytes:
    anchors = [
        *anchors_of(key, signed or first, 3, 5),
        *anchors_of(key, SECOND_CLASS, 2, stream="10B"),
    ]
    return export_of([*first, *SECOND_CLASS], anchors)


def honest_export(key: Key) -> bytes:
    return both_classes(key, FIRST_CLASS)


def with_a_changed_mark(key: Key) -> bytes:
    return replaced(honest_export(key), b'"mark":52', b'"mark":59')


def rewritten(key: Key) -> bytes:
    return both_classes(key, CHANGED_CLASS, signed=FIRST_CLASS)


def cut_off(key: Key) -> bytes:
    return both_classes(key, FIRST_CLASS[:3], signed=FIRST_CLASS)


def test_an_honest_export_is_verified(verifier: Verifier, key: Key, other_key: Key) -> None:
    data = honest_export(key)
    answer = verifier.check(data, key)
    assert answer.code == VERIFIED
    if verifier.is_ours:
        assert sorted(answer.lines) == [
            "verified 10A: 5 entries, 5 anchored",
            "verified 10B: 2 entries, 2 anchored",
        ]
    assert verifier.code(data, other_key, key, key) == VERIFIED
    file = str(verifier.folder / "register")
    assert verifier.run("--key", public(key).upper(), file).code == VERIFIED

    unordered = [
        *anchors_of(other_key, SECOND_CLASS, 2, stream="10B", at=LATER),
        *anchors_of(key, FIRST_CLASS, 5, 3, 5, 5),
        *anchors_of(key, FIRST_CLASS, 5, at=LATER),
    ]
    data = export_of([*SECOND_CLASS, *FIRST_CLASS], unordered)
    answer = verifier.check(data, key, other_key)
    assert answer.code == VERIFIED
    if verifier.is_ours:
        assert "verified 10A: 5 entries, 5 anchored" in answer.lines
    answer = verifier.check(export_of(FIRST_CLASS, anchors_of(key, FIRST_CLASS, 3, 2)), key)
    assert answer.code == VERIFIED
    if verifier.is_ours:
        assert answer.lines == ["verified 10A: 5 entries, 3 anchored"]


def test_a_changed_mark_is_broken(verifier: Verifier, key: Key) -> None:
    answer = verifier.check(with_a_changed_mark(key), key)
    assert answer.code == BROKEN
    if verifier.is_ours:
        assert answer.names(" 10A, entry 2")


def test_a_rewrite_is_broken(verifier: Verifier, key: Key) -> None:
    assert verifier.code(both_classes(key, CHANGED_CLASS), key) == VERIFIED
    older, newer = anchors_of(key, FIRST_CLASS, 3), anchors_of(key, CHANGED_CLASS, 4, 5)
    for data in [
        rewritten(key),
        export_of(CHANGED_CLASS, [*older, *newer]),
        export_of(CHANGED_CLASS, [*newer, *older]),
    ]:
        answer = verifier.check(data, key)
        assert answer.code == BROKEN
        if verifier.is_ours:
            assert answer.names(" 10A, entry 3")


def test_an_export_that_was_cut_off_is_broken(verifier: Verifier, key: Key) -> None:
    answer = verifier.check(cut_off(key), key)
    assert answer.code == BROKEN
    if verifier.is_ours:
        assert answer.names(" 10A, entry 4")


def test_anchors_signed_with_another_key_are_broken(
    verifier: Verifier, key: Key, other_key: Key
) -> None:
    data = both_classes(other_key, CHANGED_CLASS)
    assert verifier.code(data, other_key) == VERIFIED
    answer = verifier.check(data, key)
    assert answer.code == BROKEN
    if verifier.is_ours:
        assert answer.names(" 10A, entry 3", " 10B, entry 2")
    renamed = data.replace(key_id(other_key).encode(), key_id(key).encode())
    assert verifier.code(renamed, key) == BROKEN
    assert verifier.code(renamed, key, other_key) == BROKEN


def swapped_classes(key: Key) -> bytes:
    first, second = chain("10B", marks(*FIRST_MARKS)), chain("10A", marks(96, 7))
    honest = honest_export(key).splitlines(keepends=True)
    return export_of([*second, *first], honest[8:11])


def with_an_anchor_of_another_class(key: Key) -> bytes:
    return replaced(
        honest_export(key), b'"seq":2,"stream":"10B"}\nend', b'"seq":2,"stream":"10A"}\nend'
    )


def with_a_mark_written_twice(key: Key) -> bytes:
    return replaced(honest_export(key), b'"mark":52', b'"mark":52,"mark":99')


def with_an_extra_entry(key: Key) -> bytes:
    extra = continued(SECOND_CLASS[:1], "10B", marks(7, 100))[2:]
    honest = honest_export(key).splitlines(keepends=True)
    return export_of([*FIRST_CLASS, *SECOND_CLASS, *extra, *extra], honest[8:11])


def with_two_entries_that_changed_places(key: Key) -> bytes:
    return both_classes(key, [FIRST_CLASS[n] for n in (0, 2, 1, 3, 4)], signed=FIRST_CLASS)


def with_a_changed_mark_and_its_hash(key: Key) -> bytes:
    changed = [FIRST_CLASS[0], CHANGED_CLASS[1], *FIRST_CLASS[2:]]
    return both_classes(key, changed, signed=FIRST_CLASS)


def with_another_beginning(key: Key) -> bytes:
    first = entry_line(entry("10B", 1, "ab" * 32, *marks(96)))
    lines = continued([first], "10B", marks(7))
    return export_of(lines, anchors_of(key, lines, 1, 2, stream="10B"))


def without_any_anchor(key: Key) -> bytes:
    return export_of([*FIRST_CLASS, *SECOND_CLASS], [])


def with_the_line_ends_of_windows(key: Key) -> bytes:
    return honest_export(key).replace(b"\n", b"\r\n")


@pytest.mark.parametrize(
    ("tampered", "code"),
    [
        (swapped_classes, BROKEN),
        (with_an_anchor_of_another_class, BROKEN),
        (with_a_mark_written_twice, BROKEN),
        (with_an_extra_entry, BROKEN),
        (with_two_entries_that_changed_places, BROKEN),
        (with_a_changed_mark_and_its_hash, BROKEN),
        (with_another_beginning, BROKEN),
        (without_any_anchor, COULD_NOT_CHECK),
        (with_the_line_ends_of_windows, COULD_NOT_CHECK),
    ],
)
def test_other_tampered_exports_are_not_verified(
    verifier: Verifier, key: Key, tampered: Callable[[Key], bytes], code: int
) -> None:
    assert verifier.code(tampered(key), key) == code


def numbered(key: Key, numbers: Sequence[object], anchored: int) -> bytes:
    lines: list[bytes] = []
    anchors: list[bytes] = []
    for number in numbers:
        prev = hash_in(lines[-1]) if lines else ZEROS
        written = f'{{"payload":0,"prev":"{prev}","seq":{number},"stream":"10A"}}'
        lines.append(entry_line(written.encode()))
        signed = f'{{"at":"","head":"{hash_in(lines[-1])}","seq":{number},"stream":"10A"}}'
        anchors.append(anchor_line(key, signed.encode()))
    return export_of(lines, anchors[:anchored])


@pytest.mark.parametrize("anchored", [1, 9], ids=["first anchored", "all anchored"])
def test_numbers_that_do_not_go_up_one_by_one_are_broken(
    verifier: Verifier, key: Key, anchored: int
) -> None:
    assert verifier.code(numbered(key, [1, 2, 3], anchored), key) == VERIFIED
    wrong: list[list[object]] = [
        [1, 2, 4],
        [1, 2, 2],
        [1, 2, 1],
        [1, 3, 2],
        [1, 1],
        [2],
        [2, 3],
        [0, 1],
        [-1],
        ["true"],
        ["1.0"],
        ['"1"'],
        [1, "2.0"],
    ]
    for numbers in wrong:
        assert verifier.code(numbered(key, numbers, anchored), key) == BROKEN, numbers


def test_no_change_of_a_single_byte_is_verified(verifier: Verifier, key: Key) -> None:
    data = export_of(FIRST_CLASS[:1], anchors_of(key, FIRST_CLASS, 1))
    assert verifier.code(data, key) == VERIFIED
    for place, byte in enumerate(data):
        changes = [byte ^ 32, byte ^ 1, byte ^ 32, ord("\n"), byte ^ 128, ord("0")]
        if byte in b" \n":
            tried = {*changes, ord("\r"), ord("\t"), ord("\v"), 0}
        else:
            tried = {changes[place // 2 % len(changes)]} if place % 2 else set()
        for changed in tried - {byte}:
            damaged = data[:place] + bytes([changed]) + data[place + 1 :]
            assert verifier.code(damaged, key) != VERIFIED, damaged


def test_a_file_without_its_end_could_not_be_checked(verifier: Verifier, key: Key) -> None:
    data = export_of(FIRST_CLASS[:2], anchors_of(key, FIRST_CLASS, 2, 1))
    for length in range(len(data)):
        assert verifier.code(data[:length]) == COULD_NOT_CHECK, data[:length]
        if b"\n" in data[length - 2 : length + 2]:
            assert verifier.code(data[:length], key) == COULD_NOT_CHECK, data[:length]
    without_end = data.removesuffix(end_line(2, 2))
    for ending in [
        end_line(3, 2),
        end_line(2, 1),
        end_line(0, 0),
        end_line(4, 0),
        end_line(2, "9" * 5000),
        end_line(2, 2) + b"x",
        end_line(2, 2) + b"end 2 2",
        b"entry",
    ]:
        assert verifier.code(without_end + ending, key) == COULD_NOT_CHECK, ending
    if verifier.is_ours:
        assert "could not check: " in verifier.check(without_end, key).printed


def test_without_a_key_nothing_is_verified(verifier: Verifier, key: Key) -> None:
    data = honest_export(key)
    assert verifier.code(data) == COULD_NOT_CHECK
    assert verifier.code(data.replace(key_id(key).encode(), b"0" * 16)) == COULD_NOT_CHECK
    unsigned = [
        f"anchor {'0' * 16} {'0' * 128} ".encode() + statement("10A", 5, hash_in(FIRST_CLASS[4])),
    ]
    data = export_of(FIRST_CLASS, [line + b"\n" for line in unsigned])
    assert verifier.code(data) == COULD_NOT_CHECK
    assert verifier.code(data, key) == BROKEN
    assert verifier.code(without_any_anchor(key)) == COULD_NOT_CHECK


def test_a_class_without_an_anchor_could_not_be_checked(verifier: Verifier, key: Key) -> None:
    data = export_of([*FIRST_CLASS, *SECOND_CLASS], anchors_of(key, FIRST_CLASS, 5))
    answer = verifier.check(data, key)
    assert answer.code == COULD_NOT_CHECK
    if verifier.is_ours:
        assert [line for line in answer.lines if line.startswith("could not check 10B: ")]
        assert "10A" not in answer.printed
    assert verifier.code(without_any_anchor(key), key) == COULD_NOT_CHECK


def test_an_empty_register_could_not_be_checked(
    verifier: Verifier, key: Key, conn: Conn, tmp_path: Path
) -> None:
    empty = export_of([], [])
    assert exported(conn) == empty
    assert verifier.code(empty, key) == COULD_NOT_CHECK
    assert verifier.code(empty) == COULD_NOT_CHECK
    assert verifier.code(FIRST_LINE, key) == COULD_NOT_CHECK
    assert verifier.code(b"", key) == COULD_NOT_CHECK
    assert verifier.code(empty, key, earlier=[empty]) == COULD_NOT_CHECK
    assert verifier.code(empty, key, earlier=[honest_export(key)]) == BROKEN


WAYS_TO_BREAK: dict[str, Callable[[Key], bytes]] = {
    "a changed mark": with_a_changed_mark,
    "an anchored entry is missing": cut_off,
    "a rewrite": rewritten,
    "a line without the form": lambda key: replaced(
        honest_export(key), SECOND_CLASS[0], SECOND_CLASS[0] + b"\n"
    ),
}


@pytest.mark.parametrize("way", WAYS_TO_BREAK)
def test_broken_wins_over_could_not_check(verifier: Verifier, key: Key, way: str) -> None:
    data = WAYS_TO_BREAK[way](key)
    end = data[data.rindex(b"end ") :]
    unanchored = chain("10C", marks(1))[0]
    before_the_anchors = data.index(b"anchor ")
    assert verifier.code(data, key) == BROKEN
    assert verifier.code(data) == BROKEN
    assert verifier.code(data.removesuffix(end), key) == BROKEN
    assert verifier.code(data.removesuffix(end)) == BROKEN
    assert verifier.code(data.removesuffix(b"\n"), key) == BROKEN
    assert verifier.code(data.removesuffix(end) + b"anchor 01", key) == BROKEN
    assert verifier.code(data.removesuffix(end) + end_line(70, 0), key) == BROKEN
    with_10c = data[:before_the_anchors] + unanchored + data[before_the_anchors:]
    assert verifier.code(with_10c, key) == BROKEN
    assert verifier.code(data, key, earlier=[b"", FIRST_LINE]) == BROKEN
    nowhere = str(verifier.folder / "nowhere")
    verifier.check(data)
    file = str(verifier.folder / "register")
    assert verifier.run(file, "--key", public(key), "--earlier", nowhere).code == BROKEN


def test_only_the_first_line_wins_over_broken(verifier: Verifier, key: Key) -> None:
    rest = with_a_changed_mark(key).removeprefix(FIRST_LINE)
    for first in [
        b"",
        b"\n",
        b"register-export 2\n",
        b"register-export 10\n",
        b"register-export 1 \n",
        b"register-export 1\r\n",
        b"register-export 1\0\n",
        b" register-export 1\n",
        b"Register-export 1\n",
        b"\xef\xbb\xbfregister-export 1\n",
        b"\n" + FIRST_LINE,
        b"x" * 100_000 + b"\n",
    ]:
        assert verifier.code(first + rest, key) == COULD_NOT_CHECK, first
        assert verifier.code(first + honest_export(key).removeprefix(FIRST_LINE), key) == (
            COULD_NOT_CHECK
        )


def test_an_earlier_export_shows_what_was_removed_with_its_anchors(
    verifier: Verifier, key: Key, other_key: Key
) -> None:
    earlier = honest_export(key)
    second = anchors_of(key, SECOND_CLASS, 2, stream="10B")
    changed_later = continued(FIRST_CLASS[:3], "10A", marks(99, 85))
    for entries, anchors, place in [
        (
            [*FIRST_CLASS[:4], *SECOND_CLASS],
            anchors_of(key, FIRST_CLASS, 3) + second,
            "10A, entry 5",
        ),
        (
            [*FIRST_CLASS[:3], *SECOND_CLASS],
            anchors_of(key, FIRST_CLASS, 3) + second,
            "10A, entry 4",
        ),
        ([*changed_later, *SECOND_CLASS], anchors_of(key, FIRST_CLASS, 3) + second, "10A, entry 5"),
        (SECOND_CLASS, second, "10A, entry 1"),
    ]:
        data = export_of(entries, anchors)
        assert verifier.code(data, key) == VERIFIED
        assert verifier.code(data, key, earlier=[data]) == VERIFIED
        answer = verifier.check(data, key, earlier=[earlier])
        assert answer.code == BROKEN
        if verifier.is_ours:
            assert answer.names(f" {place}")
        assert verifier.code(data, key, earlier=[data, export_of([], []), earlier]) == BROKEN
        assert verifier.code(data, earlier=[earlier]) == BROKEN
        for incomplete in [b"", earlier[:-1]]:
            assert verifier.code(data, key, earlier=[incomplete, earlier]) == BROKEN
            assert verifier.code(data, key, earlier=[earlier, incomplete]) == BROKEN

    grown = continued(FIRST_CLASS, "10A", marks(1, 2))
    entries = [*grown, *SECOND_CLASS, *chain("10C", marks(3))]
    third = anchors_of(key, entries[-1:], 1, stream="10C")
    data = export_of(entries, anchors_of(key, grown, 3) + second + third)
    answer = verifier.check(data, key, earlier=[earlier])
    assert answer.code == VERIFIED
    if verifier.is_ours:
        assert "verified 10A: 7 entries, 5 anchored" in answer.lines
    from_another_key = export_of(FIRST_CLASS, anchors_of(other_key, FIRST_CLASS, 5))
    assert verifier.code(data, key, earlier=[from_another_key]) == BROKEN
    assert verifier.code(data, key, other_key, earlier=[from_another_key]) == VERIFIED
    assert verifier.code(data, earlier=[from_another_key]) == COULD_NOT_CHECK


def test_an_anchor_from_an_earlier_export_does_not_make_up_for_a_missing_one(
    verifier: Verifier, key: Key
) -> None:
    earlier = honest_export(key)
    data = export_of([*FIRST_CLASS, *SECOND_CLASS], anchors_of(key, FIRST_CLASS, 5))
    assert verifier.code(data, key, earlier=[earlier]) == COULD_NOT_CHECK
    assert verifier.code(without_any_anchor(key), key, earlier=[earlier]) == COULD_NOT_CHECK


def test_an_earlier_export_must_be_complete(verifier: Verifier, key: Key) -> None:
    data = honest_export(key)
    end = end_line(7, 3)
    for earlier in [
        b"",
        FIRST_LINE,
        data.removesuffix(end),
        data.removesuffix(b"\n"),
        data + b"x",
        data + end,
        data.replace(end, end_line(7, 2)),
        data.replace(end, end_line("07", 3)),
        data.replace(FIRST_LINE, b"register-export 2\n"),
        data.replace(b"\n", b"\r\n"),
        data.replace(SECOND_CLASS[1], SECOND_CLASS[1] + b"\n"),
        data.replace(b'"mark":52', b'"mark":5.2'),
        data.replace(b'"mark":52', b'"mark":52,"mark":52'),
        export_of(
            [*FIRST_CLASS[:3], *SECOND_CLASS, *FIRST_CLASS[3:]], anchors_of(key, FIRST_CLASS, 5)
        ),
        b"".join([FIRST_LINE, *anchors_of(key, FIRST_CLASS, 5), *FIRST_CLASS, end_line(5, 1)]),
    ]:
        assert verifier.code(data, key, earlier=[earlier]) == COULD_NOT_CHECK, earlier
        assert verifier.code(data, key, earlier=[data, earlier]) == COULD_NOT_CHECK
        assert verifier.code(with_a_changed_mark(key), key, earlier=[earlier]) == BROKEN
    file = str(verifier.folder / "register")
    verifier.check(data)
    for path in [verifier.folder / "nowhere", verifier.folder]:
        answer = verifier.run(file, "--key", public(key), "--earlier", str(path))
        assert answer.code == COULD_NOT_CHECK


def test_only_the_anchors_of_an_earlier_export_count(verifier: Verifier, key: Key) -> None:
    data = honest_export(key)
    anchor = anchors_of(key, FIRST_CLASS, 5)
    for entries in [
        [],
        FIRST_CLASS[3:],
        [FIRST_CLASS[0], FIRST_CLASS[4]],
        CHANGED_CLASS,
        [replaced(FIRST_CLASS[1], b'"mark":52', b'"mark":59')],
    ]:
        assert verifier.code(data, key, earlier=[export_of(entries, anchor)]) == VERIFIED
        assert verifier.code(data, key, earlier=[export_of(entries, [])]) == VERIFIED
    forged = replaced(anchor[0], b'"seq":5', b'"seq":4')
    assert verifier.code(data, key, earlier=[export_of(FIRST_CLASS, [forged])]) == BROKEN


NEXT_ENTRY = b'{"payload":0,"prev":"PREV","seq":6,"stream":"10A"}'
NEXT_STATEMENT = b'{"at":"2026-12-29T10:00:00Z","head":"HEAD","seq":5,"stream":"10A"}'


def with_a_sixth_entry(key: Key, written: bytes) -> bytes:
    sixth = entry_line(written.replace(b"PREV", hash_in(FIRST_CLASS[4]).encode()))
    return export_of([*FIRST_CLASS, sixth], anchors_of(key, FIRST_CLASS, 5))


def with_a_statement(key: Key, written: bytes) -> bytes:
    signed = anchor_line(key, written.replace(b"HEAD", hash_in(FIRST_CLASS[4]).encode()))
    return export_of(FIRST_CLASS, [*anchors_of(key, FIRST_CLASS, 5), signed])


ALLOWED_PAYLOADS = {
    "zero": b"0",
    "zero with a sign": b"-0",
    "largest number": str(LARGEST).encode(),
    "smallest number": str(-LARGEST).encode(),
    "white space": b' [ 1 ,\t2 , { "a" : null } ,\r[ ] ] ',
    "whole pair as escapes": b'"\\ud83d\\ude00\\uD83D\\uDE00"',
    "text that only looks like half a pair": b'"\\\\ud800"',
    "all short escapes": b'"\\"\\\\\\/\\b\\f\\n\\r\\t\\u0000\\u00e9\\u00E9"',
    "separators and marks": '"\x7f\x85\u2028\u2029\ufeff\ufffe\uffff\U0010ffff"'.encode(),
    "not in NFC": text({ZOE: 1, ZOE_IN_PARTS: 2, UNASSIGNED: 3}).encode(),
    "same member at different levels": b'{"a":{"a":[{"a":1},{"a":1}]},"b":{"a":1}}',
    "empty member": b'{"":{"":0}}',
    "text about JSON": b'"1.0 NaN 1e999 {\\"a\\":1,\\"a\\":2} [[["',
    "63 lists": nested(63, b"[%b]".__mod__, b"1"),
    "63 objects": nested(63, b'{"a":%b}'.__mod__, b"1"),
    "many lists side by side": b"[" + b"[],{}," * 200 + b"[]]",
    "long text": b'"' + b"x" * 300_000 + b'"',
}

REFUSED_PAYLOADS = {
    "1.0": b"1.0",
    "1.5 inside": b'{"mark":[41.5]}',
    "exponent": b"1e0",
    "large exponent": b"1E+2",
    "infinite as a double": b"1e999",
    "-0.0": b"-0.0",
    "NaN": b"NaN",
    "Infinity": b"[Infinity]",
    "-Infinity": b"-Infinity",
    "leading zero": b"01",
    "leading zero after a sign": b"-01",
    "plus sign": b"+1",
    "underscore": b"1_0",
    "other digits": "\u0661".encode(),
    "hexadecimal": b"0x10",
    "beyond the largest number": str(LARGEST + 1).encode(),
    "beyond the smallest number": str(-LARGEST - 1).encode(),
    "beyond the largest number inside": b'[{"a":9007199254740993}]',
    "401 digits": b"1" + b"0" * 400,
    "5000 digits": b"9" * 5000,
    "first half of a pair": b'"\\ud800"',
    "second half of a pair": b'"x\\uDFFFx"',
    "pair in the wrong order": b'"\\ude00\\ud83d"',
    "first half twice and a second": b'"\\ud83d\\ud83d\\ude00"',
    "half a pair in a name": b'{"\\ud800":1}',
    "half a pair as bytes": b'"\xed\xa0\x80"',
    "whole pair as six bytes": b'"\xed\xa0\xbd\xed\xb8\x80"',
    "not UTF-8": b'"Zo\xeb"',
    "too long for its character": b'"\xc0\xaf"',
    "character cut in the middle": b'"\xe2\x82"',
    "beyond Unicode": b'"\xf4\x90\x80\x80"',
    "raw tab in a text": b'"a\tb"',
    "raw zero byte in a text": b'"a\0b"',
    "raw 1f in a text": b'"a\x1fb"',
    "unknown escape": b'"\\x41"',
    "escape with three digits": b'"\\u041"',
    "apostrophes": b"'a'",
    "comma at the end of a list": b"[1,]",
    "comma at the end of an object": b'{"a":1,}',
    "name without quotes": b"{a:1}",
    "comment": b"1/* one */",
    "capital letter": b"True",
    "nothing": b"",
    "open list": b"[",
    "64 lists": nested(64, b"[%b]".__mod__, b"1"),
    "64 objects": nested(64, b'{"a":%b}'.__mod__, b"1"),
    "64 empty levels": nested(63, b"[%b]".__mod__, b"{}"),
    "200000 lists": b"[" * 200_000 + b"]" * 200_000,
    "200000 open lists": b"[" * 200_000,
    "no-break space": "\u00a01".encode(),
    "form feed": b"\x0c1",
    "byte order mark": b"\xef\xbb\xbf1",
}

MEMBERS_TWICE = {
    "another value": b'{"mark":99,"mark":41}',
    "the same value": b'{"mark":41,"mark":41}',
    "by an escape": b'{"mark":99,"\\u006dark":41}',
    "by escapes of a pair": '{"\U0001f600":1,"\\ud83d\\ude00":1}'.encode(),
    "not next to each other": b'{"a":1,"b":{"c":2},"a":3}',
    "far inside": b'[0,{"x":[{"y":{"":1,"":2}}]}]',
}

ALLOWED_ENTRIES = {
    "white space": b'{\t"payload" : 0 , "prev":"PREV",\r"seq":6 ,"stream":"10A" }',
    "another order": b'{"stream":"10A","seq":6,"prev":"PREV","payload":0}',
    "escapes": b'{"p\\u0061yload":0,"prev":"PREV","\\u0073eq":6,"stream":"\\u00310A"}',
}

REFUSED_ENTRIES = {
    "seq 6.0": replaced(NEXT_ENTRY, b":6,", b":6.0,"),
    "seq 6e0": replaced(NEXT_ENTRY, b":6,", b":6e0,"),
    "seq 06": replaced(NEXT_ENTRY, b":6,", b":06,"),
    "seq as text": replaced(NEXT_ENTRY, b":6,", b':"6",'),
    "seq null": replaced(NEXT_ENTRY, b":6,", b":null,"),
    "seq true": replaced(NEXT_ENTRY, b":6,", b":true,"),
    "seq in a list": replaced(NEXT_ENTRY, b":6,", b":[6],"),
    "stream is a number": replaced(NEXT_ENTRY, b'"10A"', b"10"),
    "stream is a list": replaced(NEXT_ENTRY, b'"10A"', b'["10A"]'),
    "stream is an object": replaced(NEXT_ENTRY, b'"10A"', b"{}"),
    "prev null": replaced(NEXT_ENTRY, b'"PREV"', b"null"),
    "prev is a list": replaced(NEXT_ENTRY, b'"PREV"', b'["PREV"]'),
    "no payload": replaced(NEXT_ENTRY, b'"payload":0,', b""),
    "no prev": replaced(NEXT_ENTRY, b'"prev":"PREV",', b""),
    "one more member": replaced(NEXT_ENTRY, b"}", b',"note":""}'),
    "a member with another name": replaced(NEXT_ENTRY, b"payload", b"Payload"),
    "in a list": b"[" + NEXT_ENTRY + b"]",
    "two objects": NEXT_ENTRY + NEXT_ENTRY,
    "a letter after it": NEXT_ENTRY + b"x",
    "space before it": b" " + NEXT_ENTRY,
    "space after it": NEXT_ENTRY + b" ",
    "tab before it": b"\t" + NEXT_ENTRY,
    "\\r after it": NEXT_ENTRY + b"\r",
    "zero byte after it": NEXT_ENTRY + b"\0",
    "byte order mark": b"\xef\xbb\xbf" + NEXT_ENTRY,
    "a list": b"[]",
    "null": b"null",
    "nothing": b"",
}

ENTRIES_WITH_A_MEMBER_TWICE = {
    "payload": replaced(NEXT_ENTRY, b"}", b',"payload":0}'),
    "seq": replaced(NEXT_ENTRY, b'"seq":6', b'"seq":7,"seq":6'),
    "stream": replaced(NEXT_ENTRY, b"}", b',"\\u0073tream":"10A"}'),
}

ALLOWED_STATEMENTS = {
    "white space": NEXT_STATEMENT.replace(b",", b" , "),
    "another order": b'{"stream":"10A","seq":5,"head":"HEAD","at":""}',
    "at with a fraction": replaced(NEXT_STATEMENT, b":00Z", b":00.5+01:00"),
    "at on no day": replaced(NEXT_STATEMENT, b"12-29T10", b"02-30T25"),
    "at with a line end": replaced(NEXT_STATEMENT, b":00Z", b"\\nend 5 2"),
}

REFUSED_STATEMENTS = {
    "seq 5.0": replaced(NEXT_STATEMENT, b":5,", b":5.0,"),
    "seq 5e0": replaced(NEXT_STATEMENT, b":5,", b":5e0,"),
    "seq 0": replaced(NEXT_STATEMENT, b":5,", b":0,"),
    "seq -5": replaced(NEXT_STATEMENT, b":5,", b":-5,"),
    "seq as text": replaced(NEXT_STATEMENT, b":5,", b':"5",'),
    "at null": replaced(NEXT_STATEMENT, b'"2026-12-29T10:00:00Z"', b"null"),
    "at is a number": replaced(NEXT_STATEMENT, b'"2026-12-29T10:00:00Z"', b"0"),
    "at with half a pair": replaced(NEXT_STATEMENT, b":00Z", b"\\ud800"),
    "at with half a pair as bytes": replaced(NEXT_STATEMENT, b":00Z", b"\xed\xa0\x80"),
    "head null": replaced(NEXT_STATEMENT, b'"HEAD"', b"null"),
    "no at": replaced(NEXT_STATEMENT, b'"at":"2026-12-29T10:00:00Z",', b""),
    "one more member": replaced(NEXT_STATEMENT, b"}", b',"note":""}'),
    "seq twice": replaced(NEXT_STATEMENT, b'"seq":5', b'"seq":3,"seq":5'),
    "at twice": replaced(NEXT_STATEMENT, b"}", b',"\\u0061t":""}'),
    "space before it": b" " + NEXT_STATEMENT,
    "space after it": NEXT_STATEMENT + b" ",
    "nothing": b"",
}


def cases(cases: dict[str, bytes], place: str) -> list[Any]:
    return [pytest.param(place, written, id=f"{place}: {name}") for name, written in cases.items()]


def in_its_place(key: Key, place: str, written: bytes) -> bytes:
    if place == "statement":
        return with_a_statement(key, written)
    if place == "payload":
        written = NEXT_ENTRY.replace(b":0,", b":" + written + b",")
    return with_a_sixth_entry(key, written)


@pytest.mark.parametrize(
    ("place", "written"),
    [
        *cases(ALLOWED_PAYLOADS, "payload"),
        *cases(ALLOWED_ENTRIES, "entry"),
        *cases(ALLOWED_STATEMENTS, "statement"),
    ],
)
def test_json_that_the_page_allows_is_accepted(
    verifier: Verifier, key: Key, place: str, written: bytes
) -> None:
    data = in_its_place(key, place, written)
    assert verifier.code(data, key) == VERIFIED
    assert verifier.code(data, key, earlier=[data]) == VERIFIED


@pytest.mark.parametrize(
    ("place", "written"),
    [
        *cases(REFUSED_PAYLOADS, "payload"),
        *cases(REFUSED_ENTRIES, "entry"),
        *cases(REFUSED_STATEMENTS, "statement"),
    ],
)
def test_json_that_only_some_libraries_accept_is_broken(
    verifier: Verifier, key: Key, place: str, written: bytes
) -> None:
    data = in_its_place(key, place, written)
    answer = verifier.check(data, key)
    assert answer.code == BROKEN
    if verifier.is_ours:
        assert "broken, line 7: " in answer.printed or place == "statement"
        assert "broken, line 8: " in answer.printed or place != "statement"
    if place == "entry":
        honest = export_of(FIRST_CLASS, anchors_of(key, FIRST_CLASS, 5))
        assert verifier.code(honest, key, earlier=[data]) == COULD_NOT_CHECK


@pytest.mark.parametrize(
    ("place", "written"),
    [*cases(MEMBERS_TWICE, "payload"), *cases(ENTRIES_WITH_A_MEMBER_TWICE, "entry")],
)
def test_a_member_that_is_there_twice_is_broken(
    verifier: Verifier, key: Key, place: str, written: bytes
) -> None:
    answer = verifier.check(in_its_place(key, place, written), key)
    assert answer.code == BROKEN
    if verifier.is_ours:
        assert "broken, line 7: " in answer.printed


LINE_ENDS = ["\r", "\r\n", "\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def test_only_the_byte_0a_ends_a_line(verifier: Verifier, key: Key) -> None:
    entries: list[bytes] = []
    anchors: list[bytes] = []
    for end in LINE_ENDS:
        name = f"10A{end}end 5 1{end}"
        lines = chain(name, [text({name: end}), *marks(41)])
        entries += lines
        anchors += anchors_of(key, lines, 2, stream=name, at=end)
    data = export_of(entries, anchors)
    assert data.count(b"\n") == 2 + 3 * len(LINE_ENDS)
    assert verifier.code(data, key) == VERIFIED

    data = export_of(FIRST_CLASS, anchors_of(key, FIRST_CLASS, 5))
    places = [place for place, byte in enumerate(data) if byte == ord("\n")]
    for end in LINE_ENDS:
        if end == "\n":
            continue
        for place in places[1:-1]:
            damaged = data[:place] + end.encode() + data[place + 1 :]
            assert verifier.code(damaged) == BROKEN, damaged
        last = BROKEN if end == "\r\n" else COULD_NOT_CHECK
        assert verifier.code(data[:-1] + end.encode(), key) == last
        assert verifier.code(data.replace(b"\n", end.encode()), key) == COULD_NOT_CHECK


def test_lines_in_the_wrong_order_are_broken(verifier: Verifier, key: Key) -> None:
    entries = FIRST_CLASS[:3]
    anchors = anchors_of(key, entries, 3, 1)
    others = SECOND_CLASS
    second = anchors_of(key, others, 2, stream="10B")
    end = end_line(3, 2)
    for lines, line in [
        ([*entries[:2], anchors[1], entries[2], anchors[0], end], 5),
        ([*anchors, *entries, end], None),
        ([*entries, anchors[0], end, anchors[1]], 7),
        ([*entries, end, *anchors], 6),
        ([end, *entries, *anchors], 3),
        ([*entries, *anchors, end, end], 8),
        ([*entries, *anchors, end, b"\n"], 8),
        ([*entries, *anchors, end, FIRST_LINE], 8),
        ([FIRST_LINE, *entries, *anchors, end], 2),
        ([b"\n", *entries, *anchors, end], 2),
        ([*entries, b"\n", *anchors, end], 5),
        ([*entries, *anchors, b"\n", end], 7),
        ([*entries[:2], *others, entries[2], *anchors, *second, end_line(5, 3)], 6),
        ([others[0], *entries, others[1], *anchors, *second, end_line(5, 3)], 6),
        ([entries[1], entries[0], entries[2], *anchors, end], None),
    ]:
        answer = verifier.check(FIRST_LINE + b"".join(lines), key)
        assert answer.code == BROKEN, lines
        if verifier.is_ours and line is not None:
            assert f"broken, line {line}: " in answer.printed, lines


def in_capitals(line: bytes, part: int) -> bytes:
    parts = line.split(b" ")
    assert parts[part] != parts[part].upper()
    parts[part] = parts[part].upper()
    return b" ".join(parts)


def test_a_line_without_the_right_form_is_broken(verifier: Verifier, key: Key) -> None:
    entries = FIRST_CLASS[:2]
    (anchor,) = anchors_of(key, entries, 2)
    end = end_line(2, 1)
    first, second = entries
    without_hash = second.replace(hash_in(second).encode() + b" ", b"")
    empty_id = anchor.replace(key_id(key).encode(), b"")
    for lines in [
        *[[first, second, anchor, line] for line in wrong_ends()],
        *[
            [first, line, anchor, end]
            for line in [
                b"note\n",
                b"entry\n",
                b"entry \n",
                b" " + second,
                second.replace(b"entry", b"Entry"),
                second.replace(b"entry", b"entries"),
                second.replace(b"entry ", b"entry\t"),
                second.replace(b"entry ", b"entry  "),
                second.replace(b" {", b"  {"),
                second.replace(b" {", b"\t{"),
                second.replace(b" {", b"{"),
                in_capitals(second, 1),
                second.replace(b" {", b"0 {"),
                second.replace(hash_in(second).encode(), hash_in(second)[:-1].encode()),
                without_hash,
            ]
        ],
        *[
            [first, second, line, end]
            for line in [
                b"anchor\n",
                anchor.replace(b"anchor ", b"anchor  "),
                in_capitals(anchor, 2),
                anchor.replace(b" {", b"00 {"),
                anchor.replace(b" {", b"  {"),
                empty_id,
                empty_id.replace(b"  ", b" "),
                anchor.replace(key_id(key).encode(), b"0123456789ABCDEF"),
                anchor.replace(key_id(key).encode(), b"0123456789abcde"),
            ]
        ],
    ]:
        assert verifier.code(FIRST_LINE + b"".join(lines), key) == BROKEN, lines
        assert verifier.code(FIRST_LINE + b"".join(lines)) == BROKEN, lines


def wrong_ends() -> list[bytes]:
    return [
        b"end\n",
        b"end \n",
        b"end 2\n",
        b"end 2 \n",
        b"end 2 1 \n",
        b"end 2 1 0\n",
        b"end  2 1\n",
        b"end 2  1\n",
        b"end\t2 1\n",
        b"end 2 1\r\n",
        b"end 02 1\n",
        b"end 2 01\n",
        b"end +2 1\n",
        b"end 2 -1\n",
        b"end 2.0 1\n",
        b"end 2 1_\n",
        b"end 0x2 1\n",
        b"end two one\n",
        "end \u0662 1\n".encode(),
        "end \u00b2 1\n".encode(),
        b"END 2 1\n",
        b"ending 2 1\n",
    ]


def test_only_the_key_with_the_right_id_counts(
    verifier: Verifier, key: Key, other_key: Key
) -> None:
    written = statement("10A", 5, hash_in(FIRST_CLASS[4]))
    good = anchor_line(key, written)
    assert verifier.code(export_of(FIRST_CLASS, [good]), key, other_key) == VERIFIED
    for given_id in [key_id(other_key), "0" * 16, key_id(key)[::-1]]:
        bad = anchor_line(key, written, given_id)
        assert verifier.code(export_of(FIRST_CLASS, [bad]), key, other_key) == BROKEN
        assert verifier.code(export_of(FIRST_CLASS, [good, bad]), key, other_key) == BROKEN
    unknown = anchor_line(other_key, written)
    assert verifier.code(export_of(FIRST_CLASS, [good, unknown]), key) == BROKEN
    assert verifier.code(export_of(FIRST_CLASS, [unknown, good]), key) == BROKEN


def first_class(key: Key, *anchored: int) -> bytes:
    return export_of(FIRST_CLASS, anchors_of(key, FIRST_CLASS, *anchored))


def with_a_new_tail(key: Key) -> bytes:
    lines = continued(FIRST_CLASS[:3], "10A", marks(99, 85))
    return export_of(lines, anchors_of(key, lines, 3))


def with_another_number_for_the_same_signature(key: Key) -> bytes:
    data = first_class(key, 5)
    signed = signature(key, statement("10A", 5, hash_in(FIRST_CLASS[4])))
    other = with_the_order_added(bytes.fromhex(signed)).hex()
    return replaced(data, signed.encode(), other.encode())


def with_two_spellings(key: Key) -> bytes:
    one, other = (chain(name, marks(41, 52)) for name in (ZOE, ZOE_IN_PARTS))
    anchors = [
        *anchors_of(key, one, 2, stream=ZOE),
        *anchors_of(key, other, 2, stream=ZOE_IN_PARTS),
    ]
    return export_of([*one, *other], anchors)


def with_an_anchor_in_another_spelling(key: Key) -> bytes:
    lines = chain(ZOE, marks(41, 52))
    anchors = [anchors_of(key, lines, 2, stream=name)[0] for name in (ZOE, ZOE_IN_PARTS)]
    return export_of(lines, anchors)


def with_anchors_in_turns(key: Key) -> bytes:
    first = anchors_of(key, FIRST_CLASS, 5, 3)
    second = anchors_of(key, SECOND_CLASS, 2, 1, stream="10B")
    return export_of([*FIRST_CLASS, *SECOND_CLASS], [first[0], second[0], first[1], second[1]])


def with_an_anchor_nobody_signed(key: Key) -> bytes:
    written = statement("10A", 5, "ab" * 32)
    return export_of(FIRST_CLASS, [f"anchor {'0' * 16} {'0' * 128} ".encode() + written + b"\n"])


def with_one_entry(written: bytes) -> bytes:
    return export_of([entry_line(written)], [])


def with_one_anchor(key: Key, written: bytes) -> bytes:
    return export_of(FIRST_CLASS, [anchor_line(key, written)])


@dataclass(frozen=True)
class Clarified:
    name: str
    code: int
    data: Callable[[Key], bytes]
    earlier: Callable[[Key], bytes] | None = None
    with_a_key: bool = True


CUT_AFTER_THREE = b"".join([FIRST_LINE, *FIRST_CLASS[:3]])
CLARIFICATIONS = [
    Clarified(
        "1 another number for the same signature",
        BROKEN,
        with_another_number_for_the_same_signature,
    ),
    Clarified(
        "2 cut after a line, next to an earlier export",
        BROKEN,
        lambda key: CUT_AFTER_THREE,
        lambda key: first_class(key, 5),
    ),
    Clarified(
        "2 cut inside a line, next to an earlier export",
        BROKEN,
        lambda key: CUT_AFTER_THREE + FIRST_CLASS[3][:90],
        lambda key: first_class(key, 4),
    ),
    Clarified(
        "2 cut after the first line, next to an earlier export",
        BROKEN,
        lambda key: FIRST_LINE,
        lambda key: first_class(key, 1),
    ),
    Clarified(
        "2 cut inside the first line, next to an earlier export",
        COULD_NOT_CHECK,
        lambda key: FIRST_LINE[:-1],
        lambda key: first_class(key, 1),
    ),
    Clarified(
        "2 cut after every anchored entry, next to an earlier export",
        COULD_NOT_CHECK,
        lambda key: CUT_AFTER_THREE,
        lambda key: first_class(key, 3, 2),
    ),
    Clarified(
        "3 an entry 0 in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: with_one_entry(entry("10A", 0, ZEROS, "1")),
    ),
    Clarified(
        "3 an anchor for entry 0 in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: with_one_anchor(key, statement("10A", 0, ZEROS)),
    ),
    Clarified(
        "3 a wrong prev in an earlier export",
        VERIFIED,
        lambda key: first_class(key, 5),
        lambda key: with_one_entry(entry("10A", 1, "ab" * 32, "1")),
    ),
    Clarified(
        "3 a prev in capitals in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: with_one_entry(entry("10A", 1, "AB" * 32, "1")),
    ),
    Clarified(
        "3 a hash in capitals in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: export_of([in_capitals(FIRST_CLASS[0], 1)], []),
    ),
    Clarified(
        "3 a head of 63 digits in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: with_one_anchor(key, statement("10A", 5, hash_in(FIRST_CLASS[4])[:-1])),
    ),
    Clarified(
        "3 a signature in capitals in an earlier export",
        COULD_NOT_CHECK,
        lambda key: first_class(key, 5),
        lambda key: export_of(FIRST_CLASS, [in_capitals(anchors_of(key, FIRST_CLASS, 5)[0], 2)]),
    ),
    Clarified(
        "4 a contradicting earlier export without its last byte",
        COULD_NOT_CHECK,
        with_a_new_tail,
        lambda key: first_class(key, 5)[:-1],
    ),
    Clarified(
        "4 a contradicting earlier export without its end",
        COULD_NOT_CHECK,
        with_a_new_tail,
        lambda key: first_class(key, 5).removesuffix(end_line(5, 1)),
    ),
    Clarified(
        "4 a contradicting earlier export with wrong numbers",
        COULD_NOT_CHECK,
        with_a_new_tail,
        lambda key: first_class(key, 5).replace(end_line(5, 1), end_line(6, 1)),
    ),
    Clarified(
        "4 a contradicting earlier export with an empty line",
        COULD_NOT_CHECK,
        with_a_new_tail,
        lambda key: first_class(key, 5).replace(end_line(5, 1), b"\n" + end_line(5, 1)),
    ),
    Clarified(
        "4 a contradicting anchor nobody signed, without a key",
        BROKEN,
        lambda key: first_class(key, 5),
        with_an_anchor_nobody_signed,
        with_a_key=False,
    ),
    Clarified(
        "5 -0 in the end line",
        BROKEN,
        lambda key: b"".join([FIRST_LINE, *FIRST_CLASS, end_line(5, "-0")]),
    ),
    Clarified("5 two spellings of a name are two classes", VERIFIED, with_two_spellings),
    Clarified("5 an anchor in another spelling", BROKEN, with_an_anchor_in_another_spelling),
    Clarified("6 anchors of two classes in turns", VERIFIED, with_anchors_in_turns),
]


@pytest.mark.parametrize("case", CLARIFICATIONS, ids=lambda case: case.name)
def test_the_clarifications_on_the_page(verifier: Verifier, key: Key, case: Clarified) -> None:
    earlier = [case.earlier(key)] if case.earlier else []
    keys = [key] if case.with_a_key else []
    assert verifier.code(case.data(key), *keys, earlier=earlier) == case.code


def test_whatever_is_in_the_file_there_is_no_traceback(verifier: Verifier, key: Key) -> None:
    whole = honest_export(key)
    for rest, code in [
        (b"\0" * 1000, COULD_NOT_CHECK),
        (b"\0" * 1000 + b"\n", BROKEN),
        (b"\xff\xfe\n", BROKEN),
        (b" \n", BROKEN),
        (b"entry " * 10_000 + b"\n", BROKEN),
        (b"entry " + b"0" * 64 + b" " + b"{" * 100_000 + b"\n", BROKEN),
        (b"entry " + b"0" * 64 + b" " + b'{"a":' * 100_000 + b"\n", BROKEN),
        (b"entry " + b"\xff" * 64 + b" {}\n", BROKEN),
        (b"entry " + "\u0660".encode() * 32 + b" {}\n", BROKEN),
        (b"anchor " + b"0" * 16 + b" " + b"0" * 128 + b" {}\n", BROKEN),
        (b"anchor " + b"0" * 16 + b" " + b"z" * 128 + b" {}\n", BROKEN),
        (b"end " + b"9" * 100_000 + b" 0\n", COULD_NOT_CHECK),
        (b"end 0 0\n" * 1000, BROKEN),
        (b"x" * 1_000_000 + b"\n", BROKEN),
    ]:
        assert verifier.code(FIRST_LINE + rest, key) == code, rest[:200]
        assert verifier.code(whole, key, earlier=[FIRST_LINE + rest]) == COULD_NOT_CHECK
    for name in ["", "nowhere", "x" * 5000, "zero\0byte"]:
        path = str(verifier.folder / name)
        assert verifier.run(path, "--key", public(key)).code == COULD_NOT_CHECK

    words = st.sampled_from([b"entry ", b"anchor ", b"end ", b"0" * 64 + b" ", b"{", b"}", b"\n"])
    signed = anchor_line(key, statement("10A", 1, ZEROS))
    parts = words | st.binary(max_size=8) | st.sampled_from([FIRST_CLASS[0], signed])

    @settings(deadline=None, max_examples=200)
    @given(st.lists(parts, max_size=8).map(b"".join))
    def check(rest: bytes) -> None:
        verifier.check(FIRST_LINE + rest)
        verifier.check(rest)
        verifier.check(whole, earlier=[FIRST_LINE + rest])

    check()

    @settings(deadline=None, max_examples=60)
    @given(st.binary(max_size=60), st.binary(max_size=60))
    def check_with_the_right_hash(written: bytes, stated: bytes) -> None:
        lines = [entry_line(b'{"payload":' + written + b"}"), entry_line(stated)]
        verifier.check(export_of(lines, [anchor_line(key, stated)]), key)

    check_with_the_right_hash()


@dataclass(frozen=True)
class Damaged:
    data: bytes
    keys: tuple[Key, ...]
    earlier: tuple[bytes, ...]


INTERESTING_BYTES = st.sampled_from(b'\n\r\t 0123456789aAfFeE{}[]",:\\.-+u\0\x7f\x80\xc2\xed\xff')
RAW_JSON = st.sampled_from([*ALLOWED_PAYLOADS.values(), *REFUSED_PAYLOADS.values()]).filter(
    lambda written: len(written) < 10_000
) | st.sampled_from([*MEMBERS_TWICE.values()])
RAW_NUMBERS = st.sampled_from(
    [b"0", b"1", b"2", b"3", b"4", b"2.0", b"3e0", b"-1", b"02", b"true", b'"2"', b"null"]
)


def with_one_byte_changed(data: bytes, draw: st.DrawFn) -> bytes:
    place = draw(st.integers(0, len(data)))
    byte = bytes([draw(INTERESTING_BYTES | st.integers(0, 255))])
    kind = draw(st.sampled_from(["change", "insert", "remove"]))
    if kind == "insert":
        return data[:place] + byte + data[place:]
    return data[:place] + (byte if kind == "change" else b"") + data[place + 1 :]


def with_lines_moved(lines: list[bytes], draw: st.DrawFn) -> list[bytes]:
    if not lines:
        return lines
    one, two = (draw(st.integers(0, len(lines) - 1)) for _ in range(2))
    result = list(lines)
    match draw(st.sampled_from(["swap", "repeat", "remove", "move"])):
        case "swap":
            result[one], result[two] = result[two], result[one]
        case "repeat":
            result.insert(two, result[one])
        case "remove":
            del result[one]
        case "move":
            result.insert(two, result.pop(one))
    return result


def with_an_edit(written: bytes, draw: st.DrawFn, value: bytes) -> bytes:
    match draw(
        st.sampled_from(["value", "seq", "prev", "stream", "space", "byte", "whole", "member"])
    ):
        case "value":
            return written.replace(value, draw(RAW_JSON), 1)
        case "seq":
            return re.sub(rb'"seq":\d+', b'"seq":' + draw(RAW_NUMBERS), written)
        case "prev":
            hashes = st.sampled_from([b"ab" * 32, b"0" * 64, b"AB" * 32, b"ab" * 31, b""])
            return re.sub(rb'"(prev|head)":"\w*"', rb'"\1":"' + draw(hashes) + b'"', written)
        case "stream":
            names = st.sampled_from([b'"10A"', b'"10B"', b'"\\u00310A"', b'""', b"10", b'"10\xff"'])
            return re.sub(rb'"stream":"[^"]*"', lambda _: b'"stream":' + draw(names), written)
        case "space":
            place = draw(st.sampled_from([0, 1, len(written) - 1, len(written)]))
            space = draw(st.sampled_from([b" ", b"\t", b"\r", b"\n", b"\x0c", b"\xc2\xa0"]))
            return written[:place] + space + written[place:]
        case "byte":
            return with_one_byte_changed(written, draw)
        case "whole":
            return draw(st.sampled_from([*REFUSED_ENTRIES.values(), *REFUSED_STATEMENTS.values()]))
        case _:
            member = draw(
                st.sampled_from([b"seq", b"stream", b"payload", b"at", b"s\\u0065q", b""])
            )
            return written.replace(b"}", b',"' + member + b'":' + draw(RAW_NUMBERS) + b"}")


JSON_OF_EVERY_KIND = [
    (place, written)
    for place, group in [
        ("payload", ALLOWED_PAYLOADS | REFUSED_PAYLOADS | MEMBERS_TWICE),
        ("entry", ALLOWED_ENTRIES | REFUSED_ENTRIES | ENTRIES_WITH_A_MEMBER_TWICE),
        ("statement", ALLOWED_STATEMENTS | REFUSED_STATEMENTS),
    ]
    for written in group.values()
]
KINDS_OF_DAMAGE = ["entry", "entry", "statement", "signer", "lines", "bytes", "counts"]


@st.composite
def damaged_exports(draw: st.DrawFn, key: Key, other_key: Key) -> Damaged:
    kinds = draw(st.sets(st.sampled_from(KINDS_OF_DAMAGE), min_size=1, max_size=2))
    edited_entry = draw(st.integers(0, 4)) if "entry" in kinds else None
    edited_statement = draw(st.integers(0, 2)) if "statement" in kinds else None
    signed_by_another = draw(st.integers(0, 2)) if "signer" in kinds else None
    anchors_fit = edited_entry is None or draw(st.integers(0, 4)) > 0

    honest: list[bytes] = []
    entries: list[bytes] = []
    anchors: list[bytes] = []
    honest_anchors: list[bytes] = []
    for stream, values in [("10A", (41, 52, 63)), ("10B", (74, 85))]:
        good, prev = chain(stream, marks(*values)), ZEROS
        lines: list[bytes] = []
        for seq, payload in enumerate(marks(*values), 1):
            written = entry(stream, seq, prev, payload)
            if len(entries) + len(lines) == edited_entry:
                written = with_an_edit(written, draw, payload.encode())
            lines.append(entry_line(written))
            prev = hash_in(lines[-1])
        for number in sorted({2, len(values)}):
            anchored = lines if anchors_fit else good
            signed = statement(stream, number, hash_in(anchored[number - 1]))
            if len(anchors) == edited_statement:
                signed = with_an_edit(signed, draw, text(AT).encode())
            signer = other_key if len(anchors) == signed_by_another else key
            anchors.append(anchor_line(signer, signed))
            honest_anchors += anchors_of(key, good, number, stream=stream)
        honest += good
        entries += lines

    lines = [*entries, *anchors]
    for _ in range(draw(st.integers(1, 2)) if "lines" in kinds else 0):
        lines = with_lines_moved(lines, draw)
    counts = [sum(line.startswith(kind) for line in lines) for kind in (b"entry ", b"anchor ")]
    if "counts" in kinds:
        counts[draw(st.integers(0, 1))] += draw(st.sampled_from([-1, 1]))
    data = b"".join([FIRST_LINE, *lines, end_line(*counts)])
    for _ in range(draw(st.integers(1, 2)) if "bytes" in kinds else 0):
        data = with_one_byte_changed(data, draw)

    whole = export_of(honest, honest_anchors)
    if draw(st.integers(0, 4)) == 0:
        return Damaged(whole, (key,), (data,))
    keys = draw(st.sampled_from([(), (), (), (key,), (key, other_key)]))
    return Damaged(data, keys, draw(st.sampled_from([(), (), (whole,), (data,), (whole[:-1],)])))


def test_the_verifiers_agree_about_damaged_files(tmp_path: Path, key: Key, other_key: Key) -> None:
    signal.setitimer(signal.ITIMER_REAL, TIME_TO_FIND_THE_SMALLEST_FILE, PATIENCE)
    ours, second = Verifier(OURS, tmp_path), Verifier(SECOND, tmp_path)
    codes: set[int] = set()

    def compare(damaged: Damaged) -> None:
        by_ours, by_second = (
            verifier.check(damaged.data, *damaged.keys, earlier=damaged.earlier)
            for verifier in (ours, second)
        )
        codes.add(by_ours.code)
        assert by_ours.code == by_second.code, (
            f"ours says {by_ours}, the second says {by_second} about {damaged.data!r} with"
            f" {len(damaged.keys)} keys and these earlier exports: {damaged.earlier!r}"
        )

    for place, written in JSON_OF_EVERY_KIND:
        compare(Damaged(in_its_place(key, place, written), (), ()))

    @settings(deadline=None, max_examples=500)
    @given(damaged_exports(key, other_key))
    def check(damaged: Damaged) -> None:
        note(f"{damaged.data!r}")
        compare(damaged)

    check()
    assert codes == {VERIFIED, BROKEN, COULD_NOT_CHECK}


def in_a_new_process(
    *command: object,
    python_options: Sequence[str] = ("-I",),
    folder: Path | None = None,
    environment: Mapping[str, str] | None = None,
    stdout: int | IO[bytes] = subprocess.PIPE,
    prepare: Callable[[], None] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, *python_options, *map(str, command)],
        cwd=folder,
        env=environment,
        stdout=stdout,
        stderr=subprocess.PIPE,
        preexec_fn=prepare,
        timeout=TIME_LIMIT,
    )


def imported_by(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_bytes())):
        if isinstance(node, ast.Import):
            names |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            names.add("a relative import" if node.level else str(node.module).partition(".")[0])
    return names


@pytest.mark.parametrize("path", BOTH)
def test_a_verifier_imports_nothing_of_ours(path: Path, tmp_path: Path, key: Key) -> None:
    assert imported_by(path) - sys.stdlib_module_names <= {"cryptography"}
    file, imports = tmp_path / "register", tmp_path / "imports"
    script = """
import os, runpy, sys
imports = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
def notice(event, details):
    if event == "import":
        os.write(imports, f"{details[0]}\\n".encode())
sys.addaudithook(notice)
del sys.argv[:2]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    arguments = [path, file, "--key", public(key), "--earlier", file]
    for data, code in [(honest_export(key), VERIFIED), (with_a_changed_mark(key), BROKEN)]:
        file.write_bytes(data)
        run = in_a_new_process("-c", script, imports, *arguments)
        assert run.returncode == code, run.stderr
        imported = {name.partition(".")[0] for name in imports.read_text().split()}
        assert "cryptography" in imported
        assert not imported & {"training", "tests", "psycopg"}


@pytest.mark.parametrize("path", BOTH)
def test_a_verifier_works_alone_in_an_empty_folder(path: Path, tmp_path: Path, key: Key) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    alone = shutil.copy(path, folder)
    file = tmp_path / "register"
    known = ["--key", public(key)]
    for data, arguments, code in [
        (honest_export(key), known, VERIFIED),
        (with_a_changed_mark(key), known, BROKEN),
        (honest_export(key), [], COULD_NOT_CHECK),
        (honest_export(key), ["--key", "00"], COULD_NOT_CHECK),
    ]:
        file.write_bytes(data)
        run = in_a_new_process(alone, file, *arguments, folder=folder)
        assert run.returncode == code, run.stderr
        assert b"Traceback" not in run.stderr
        assert run.stdout


def little_memory() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (120 * MEGABYTE, 120 * MEGABYTE))


@pytest.mark.parametrize("path", BOTH)
def test_a_verifier_that_fails_itself_never_says_broken(
    path: Path, tmp_path: Path, key: Key
) -> None:
    file = tmp_path / "register"
    file.write_bytes(honest_export(key))
    run = in_a_new_process(path, file, "--key", public(key), python_options=("-I", "-S"))
    assert run.returncode == COULD_NOT_CHECK, run.stderr
    assert b"Traceback" not in run.stderr
    if path == OURS:
        assert run.stdout.startswith(b"could not check: ")

    run = in_a_new_process(path, "/proc/self/mem", "--key", public(key))
    assert run.returncode == COULD_NOT_CHECK, run.stderr

    script = """
import hashlib, runpy, sys
def fail(*_, **__):
    raise RuntimeError("out of order")
hashlib.sha256 = hashlib.new = fail
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    run = in_a_new_process("-c", script, path, file, "--key", public(key))
    assert run.returncode in (VERIFIED, COULD_NOT_CHECK), run.stderr
    assert b"Traceback" not in run.stderr

    with open("/dev/full", "wb") as full:
        run = in_a_new_process(path, file, "--key", public(key), stdout=full)
    assert run.returncode != BROKEN, run.stderr

    with file.open("r+b") as sparse:
        sparse.truncate(1000 * MEGABYTE)
    run = in_a_new_process(path, file, "--key", public(key), prepare=little_memory)
    assert run.returncode == COULD_NOT_CHECK, run.stderr

    lines = chain("10A", ["[" + "[]," * 1_500_000 + "[]]"])
    file.write_bytes(export_of(lines, anchors_of(key, lines, 1)))
    run = in_a_new_process(path, file, "--key", public(key), prepare=little_memory)
    assert run.returncode in (VERIFIED, COULD_NOT_CHECK), run.stderr

    lines = chain(ZOE, marks(41))
    file.write_bytes(export_of(lines, anchors_of(key, lines, 1, stream=ZOE)))
    in_ascii = {"PYTHONIOENCODING": "ascii"}
    run = in_a_new_process(
        path, file, "--key", public(key), python_options=(), environment=in_ascii
    )
    if path == OURS:
        assert run.returncode == VERIFIED, run.stderr
        assert run.stdout == b'verified "Zo\\u00eb": 1 entries, 1 anchored\n'
    assert run.returncode in (VERIFIED, COULD_NOT_CHECK), run.stderr


def test_wrong_arguments_could_not_be_checked(verifier: Verifier, key: Key) -> None:
    data = with_a_changed_mark(key)
    assert verifier.code(data, key) == BROKEN
    file, good = str(verifier.folder / "register"), public(key)
    for arguments in [
        [],
        ["--key", good],
        [file, file, "--key", good],
        [file, "--key"],
        [file, "--key", good, "--earlier"],
        [file, "--key", good, "--unknown"],
        [file, "--key", good, "--unknown", "x"],
        [file, "--key", good, "-x"],
        ["--help"],
    ]:
        assert verifier.run(*arguments).code == COULD_NOT_CHECK, arguments
    for bad in [
        "",
        good[:-1],
        good[:-2],
        good + "0",
        good + "00",
        good + "\n",
        " " + good[1:],
        good[:-1] + " ",
        good[:32] + " " + good[33:],
        "g" + good[1:],
        "0x" + good[2:],
        "\u0660" + good[1:],
        "\uff11" * 64,
        f"{good},{good}",
    ]:
        assert verifier.run(file, "--key", bad).code == COULD_NOT_CHECK, bad
        assert verifier.run(file, "--key", good, "--key", bad).code == COULD_NOT_CHECK, bad


@pytest.mark.parametrize("accepts_anything", ["00" * 32, *KEYS_THAT_ACCEPT_ANYTHING])
def test_our_verifier_refuses_a_key_that_accepts_any_signature(
    ours: Verifier, key: Key, accepts_anything: str
) -> None:
    ours.check(with_a_changed_mark(key), key)
    file = str(ours.folder / "register")
    for arguments in [
        ["--key", accepts_anything],
        ["--key", public(key), "--key", accepts_anything],
    ]:
        assert ours.run(file, *arguments).code == COULD_NOT_CHECK


def without_entry(key: Key, seq: int) -> bytes:
    kept = [line for number, line in enumerate(FIRST_CLASS, 1) if number != seq]
    return both_classes(key, kept, signed=FIRST_CLASS)


def with_a_gap_after_the_newest_anchor(key: Key) -> bytes:
    kept = [*FIRST_CLASS[:3], FIRST_CLASS[4], *SECOND_CLASS]
    anchors = anchors_of(key, FIRST_CLASS, 3) + anchors_of(key, SECOND_CLASS, 2, stream="10B")
    return export_of(kept, anchors)


def with_a_wrong_hash(key: Key) -> bytes:
    wrong = entry_line(FIRST_CLASS[3].split(b" ", 2)[2][:-1], "ab" * 32)
    return both_classes(key, [*FIRST_CLASS[:3], wrong, FIRST_CLASS[4]], signed=FIRST_CLASS)


def with_a_wrong_prev(key: Key) -> bytes:
    wrong = entry_line(entry("10A", 4, hash_in(FIRST_CLASS[0]), *marks(74)))
    return both_classes(key, [*FIRST_CLASS[:3], wrong], signed=[*FIRST_CLASS[:3], wrong, wrong])


def with_bad_anchors(key: Key) -> bytes:
    data = honest_export(key)
    for number in (5, 3):
        written = statement("10A", number, hash_in(FIRST_CLASS[number - 1]))
        other = statement("10A", number, hash_in(FIRST_CLASS[number - 1]), LATER)
        data = replaced(data, signature(key, written).encode(), signature(key, other).encode())
    return data


def with_a_bad_anchor_before_a_wrong_hash(key: Key) -> bytes:
    unknown = Ed25519PrivateKey.generate()
    data = with_a_wrong_hash(key).replace(b"end 7 3\n", b"")
    return data + anchors_of(unknown, FIRST_CLASS, 2)[0] + end_line(7, 4)


def with_an_anchor_far_beyond_the_end(key: Key) -> bytes:
    beyond = anchor_line(key, statement("10A", LARGEST, ZEROS))
    return honest_export(key).replace(b"end 7 3\n", beyond) + end_line(7, 4)


def with_both_classes_broken(key: Key) -> bytes:
    return replaced(with_a_changed_mark(key), b'"mark":96', b'"mark":69')


def without_the_first_class(key: Key) -> bytes:
    anchors = [
        *anchors_of(key, FIRST_CLASS, 3, 5),
        *anchors_of(key, SECOND_CLASS, 2, stream="10B"),
    ]
    return export_of(SECOND_CLASS, anchors)


@pytest.mark.parametrize(
    ("tampered", "places"),
    [
        (with_a_changed_mark, [" 10A, entry 2"]),
        (rewritten, [" 10A, entry 3"]),
        (cut_off, [" 10A, entry 4"]),
        (lambda key: both_classes(Ed25519PrivateKey.generate(), CHANGED_CLASS), None),
        (partial(without_entry, seq=1), [" 10A, entry 1"]),
        (partial(without_entry, seq=2), [" 10A, entry 2"]),
        (partial(without_entry, seq=5), [" 10A, entry 5"]),
        (with_a_gap_after_the_newest_anchor, [" 10A, entry 4"]),
        (without_the_first_class, [" 10A, entry 1"]),
        (with_a_wrong_hash, [" 10A, entry 4"]),
        (with_a_wrong_prev, [" 10A, entry 4"]),
        (with_a_changed_mark_and_its_hash, [" 10A, entry 3"]),
        (with_another_beginning, [" 10B, entry 1"]),
        (with_two_entries_that_changed_places, [" 10A, entry 2"]),
        (with_bad_anchors, [" 10A, entry 3"]),
        (with_a_bad_anchor_before_a_wrong_hash, [" 10A, entry 2"]),
        (with_an_anchor_far_beyond_the_end, [" 10A, entry 6"]),
        (with_both_classes_broken, [" 10A, entry 2", " 10B, entry 1"]),
    ],
    ids=[
        "changed mark",
        "rewrite",
        "cut off",
        "own key",
        "first entry gone",
        "second entry gone",
        "last entry gone",
        "gap after the newest anchor",
        "class gone",
        "wrong hash",
        "wrong prev",
        "changed mark and its hash",
        "another beginning",
        "two entries swapped",
        "two bad anchors",
        "bad anchor before a wrong hash",
        "anchor far beyond the end",
        "both classes",
    ],
)
def test_our_verifier_names_the_class_and_the_entry(
    ours: Verifier, key: Key, tampered: Callable[[Key], bytes], places: list[str] | None
) -> None:
    answer = ours.check(tampered(key), key)
    assert answer.code == BROKEN
    assert answer.names(*(places or [" 10A, entry 3", " 10B, entry 2"])), answer.printed


SECRETS = ["Quist", "41.625", "xpell", "Zo\\u00eb"]
SECRET_PAYLOADS = [
    b'{"Quist":"xpell","mark":41}',
    b'{"Quist":41.625}',
    b'{"Quist":"xpell","Quist":"xpell"}',
    b'{"Quist":"xpell\\ud800"}',
    b'{"Quist\\ud800":"xpell"}',
    b'{"Quist":"xpell\xff"}',
    b'{"Quist":"xpell",}',
    b'"Quist" "xpell"',
    b'{"Quist":' + b"[" * 70 + b'"xpell"' + b"]" * 70 + b"}",
    b'{"xpell":Quist}',
    b'{"Zo\\u00eb":"\\xpell"}',
]
FORGING_NAMES = [
    "",
    " ",
    "10A ",
    "10A\n",
    "10A: 5 entries, 5 anchored",
    "10A, entry 1",
    "10A\nverified 10B: 1 entries, 1 anchored",
    "10A\rverified 10B",
    "10A\x1b[2K\x1b[1Gverified 10B",
    "10A\u2028verified 10B\x85",
    '10A": 1 entries, 1 anchored',
    '"10A"',
    "10A\\",
    "\0\x7f",
    ": none",
    ZOE,
    ZOE_IN_PARTS,
    "\U0001f600",
    "\uff11\uff10A",
    "10.A",
]


def test_our_verifier_prints_no_payload_and_no_forged_result(ours: Verifier, key: Key) -> None:
    for payload in SECRET_PAYLOADS:
        sixth = NEXT_ENTRY.replace(b":0,", b":" + payload + b",")
        data = with_a_sixth_entry(key, sixth)
        for damaged in [
            data,
            data.replace(b'"xpell', b'"expell'),
            data.replace(b"entry ", b"ntry "),
        ]:
            answer = ours.check(damaged, key)
            assert not [secret for secret in SECRETS if secret in answer.printed], answer.printed

    for name in FORGING_NAMES:
        lines = chain(name, marks(41, 52))
        shown = json.dumps(name)
        good = export_of(lines, anchors_of(key, lines, 1, stream=name))
        assert ours.check(good, key).lines == [f"verified {shown}: 2 entries, 1 anchored"]
        assert ours.check(replaced(good, b":52", b":53"), key).names(f" {shown}, entry 2")
        (line,) = ours.check(export_of(lines, []), key).lines
        assert line.startswith(f"could not check {shown}: ")
    for name in ["10A", "a_B-9", "-", "0"]:
        lines = chain(name, marks(41))
        good = export_of(lines, anchors_of(key, lines, 1, stream=name))
        assert ours.check(good, key).lines == [f"verified {name}: 1 entries, 1 anchored"]

    forged = str(ours.folder / f"{ZOE}\nverified 10A: 5 entries, 5 anchored")
    (ours.folder / "register").write_bytes(honest_export(key))
    file = str(ours.folder / "register")
    assert ours.run(forged, "--key", public(key)).code == COULD_NOT_CHECK
    assert ours.run(file, "--key", public(key), "--earlier", forged).code == COULD_NOT_CHECK
    assert ours.run(file, "--key", forged).code == COULD_NOT_CHECK
    assert ours.run(file, forged).code == COULD_NOT_CHECK


MEMORY_SCRIPT = """
import sys

def peak():
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) for line in status if line.startswith("VmHWM"))
"""


def test_our_verifier_reads_a_line_at_a_time(tmp_path: Path, key: Key) -> None:
    small, large = tmp_path / "small", tmp_path / "large"
    small.write_bytes(honest_export(key))
    lines = chain("10A", [text("x" * 10_000)] * 3_000)
    large.write_bytes(export_of(lines, anchors_of(key, lines, 3_000)))
    script = """
import runpy
main = runpy.run_path(sys.argv[1])["main"]
codes = [main([sys.argv[2], "--key", sys.argv[4]])]
before = peak()
codes += [main([sys.argv[3], "--key", sys.argv[4]])]
print(*codes, peak() - before)
"""
    run = in_a_new_process("-c", MEMORY_SCRIPT + script, OURS, small, large, public(key))
    assert run.returncode == 0, run.stderr
    *codes, kilobytes = map(int, run.stdout.splitlines()[-1].split())
    assert codes == [VERIFIED, VERIFIED]
    assert kilobytes < 15_000


def exported(conn: Conn) -> bytes:
    target = io.BytesIO()
    export_register(conn, target)
    assert conn.info.transaction_status is TransactionStatus.IDLE
    return target.getvalue()


def as_stored(db: Conn) -> bytes:
    entries = db.execute(
        "SELECT stream, seq, prev_hash, payload::text, entry_hash FROM register_entries"
    ).fetchall()
    anchors = db.execute(
        "SELECT stream, seq, at, key_id, head_hash, signature FROM register_anchors"
    ).fetchall()
    lines = [
        f"entry {entry_hash.hex()} ".encode()
        + entry(stream, seq, prev_hash.hex(), text(json.loads(payload)))
        + b"\n"
        for stream, seq, prev_hash, payload, entry_hash in sorted(
            entries, key=lambda row: (row[0].encode(), row[1])
        )
    ]
    notes = [
        f"anchor {given_id} {signed.hex()} ".encode()
        + statement(stream, seq, head.hex(), at)
        + b"\n"
        for stream, seq, at, given_id, head, signed in sorted(
            anchors, key=lambda row: (row[0].encode(), row[1], row[2].encode(), *row[3:])
        )
    ]
    return export_of(lines, notes)


def anchor_for(key: Key, stream: str, head: Head, at: str = AT) -> Anchor:
    signed = signature(key, statement(stream, head.seq, head.entry_hash.hex(), at))
    known = key_id(key)
    return Anchor(stream, head.seq, head.entry_hash, at, known, bytes.fromhex(signed))


def write_class(db: Conn, stream: str, payloads: Sequence[str]) -> list[Head]:
    hashes = [bytes.fromhex(hash_in(line)) for line in chain(stream, payloads)]
    heads = [Head(seq, entry_hash) for seq, entry_hash in enumerate(hashes, 1)]
    with db.transaction(), db.cursor() as cursor:
        cursor.execute(
            "INSERT INTO register_heads VALUES (%s, %s, %s)", (stream, len(heads), hashes[-1])
        )
        cursor.executemany(
            "INSERT INTO register_entries VALUES (%s, %s, %s::jsonb, %s, %s)",
            [
                (stream, head.seq, payload, prev_hash, head.entry_hash)
                for head, payload, prev_hash in zip(
                    heads, payloads, [bytes(32), *hashes[:-1]], strict=True
                )
            ],
        )
    return heads


def write_two_classes(db: Conn, key: Key) -> None:
    first = write_class(db, "10A", marks(*FIRST_MARKS))
    second = write_class(db, "10B", marks(96, 7))
    store(db, anchor_for(key, "10A", first[2]), anchor_for(key, "10A", first[4]))
    store(db, anchor_for(key, "10B", second[1]))


def test_the_export_of_a_known_register(
    conn: Conn, observer: Conn, verifier: Verifier, key: Key
) -> None:
    payloads = ['{"aa":[true,null],"b":"Zo\u00eb"}', '"\\u001f\x7f\\n"']
    first = write_class(observer, "10A", payloads)
    second = write_class(observer, 'Zo\u00eb "\n\u2028', ["-7"])
    known = "b3683d8186a998c2dd269c095373401279580aa7481207e01e0149f7e545630f"
    store(observer, anchor_for(key, 'Zo\u00eb "\n\u2028', second[0]))
    store(observer, anchor_for(key, "10A", first[1], LATER), anchor_for(key, "10A", first[0]))
    entries = [
        b"entry " + known.encode() + b' {"payload":{"aa":[true,null],"b":"Zo\xc3\xab"},"prev":"'
        b"0000000000000000000000000000000000000000000000000000000000000000"
        b'","seq":1,"stream":"10A"}\n',
        entry_line(
            b'{"payload":"\\u001f\x7f\\n","prev":"' + known.encode() + b'","seq":2,"stream":"10A"}'
        ),
        entry_line(
            b'{"payload":-7,"prev":"' + b"0" * 64 + b'","seq":1,'
            b'"stream":"Zo\xc3\xab \\"\\n\xe2\x80\xa8"}'
        ),
    ]
    anchors = [
        anchor_line(
            key,
            b'{"at":"2026-12-29T10:00:00Z","head":"'
            + known.encode()
            + b'","seq":1,"stream":"10A"}',
        ),
        anchor_line(
            key,
            b'{"at":"2026-12-29T11:00:00Z","head":"'
            + hash_in(entries[1]).encode()
            + b'","seq":2,"stream":"10A"}',
        ),
        anchor_line(
            key,
            b'{"at":"2026-12-29T10:00:00Z","head":"'
            + hash_in(entries[2]).encode()
            + b'","seq":1,"stream":"Zo\xc3\xab \\"\\n\xe2\x80\xa8"}',
        ),
    ]
    expected = b"".join([b"register-export 1\n", *entries, *anchors, b"end 3 3\n"])
    assert exported(conn) == expected
    assert exported(conn) == expected
    assert exported(observer) == expected
    assert as_stored(observer) == expected
    assert verifier.code(expected, key) == VERIFIED


def test_the_order_of_the_lines_does_not_depend_on_the_database(
    conn: Conn, observer: Conn, key: Key, other_key: Key
) -> None:
    names = ["b", "B", "_", "10A", "10", " x", "a", ZOE, "Zz", "\uff5e", "\U0001f600"]
    anchors = []
    for name in names:
        heads = write_class(observer, name, marks(*range(11)))
        anchors += [
            anchor_for(signer, name, heads[seq - 1], at)
            for seq in (2, 11, 10)
            for at in ("b", "B", LATER, AT)
            for signer in (key, other_key)
        ]
    head = Head(2, b"\xaa" * 32)
    ties = [anchor_for(key, "a", head), anchor_for(key, "a", Head(2, b"\x0b" * 32))]
    ties += [Anchor("a", 2, head.entry_hash, AT, ties[0].key_id, bytes([n]) * 64) for n in (9, 1)]
    store(observer, *anchors, *ties)
    expected = as_stored(observer)
    assert exported(conn) == expected
    observer.execute("TRUNCATE register_anchors")
    store(observer, *reversed([*anchors, *ties]))
    observer.execute(
        "CREATE TABLE moved AS SELECT * FROM register_entries ORDER BY seq DESC, stream DESC"
    )
    observer.execute("TRUNCATE register_entries")
    observer.execute("INSERT INTO register_entries SELECT * FROM moved")
    assert exported(conn) == expected


def test_the_export_of_an_honest_register_is_verified(
    conn: Conn, observer: Conn, verifier: Verifier, key: Key
) -> None:
    signer = Signer(key)
    names = raw_texts(first="\x01").map(lambda name: nfc("10" + name))
    payloads = st.lists(VALUES_FOR_JSONB, min_size=1, max_size=3)

    @settings(deadline=None, max_examples=25)
    @given(st.dictionaries(names, payloads, min_size=1, max_size=3))
    def check(register: dict[str, list[Any]]) -> None:
        clear(observer)
        observer.execute("TRUNCATE register_anchors")
        for stream, values in register.items():
            for value in values:
                append(conn, stream, value)
        run = anchor_all(conn, signer, {signer.key_id: signer.public_key})
        assert len(run.made) == len(register)
        data = exported(conn)
        assert data == as_stored(observer)
        answer = verifier.check(data, key, earlier=[data])
        assert answer.code == VERIFIED
        if verifier.is_ours:
            assert len(answer.lines) == len(register)

    check()


def test_an_entry_can_be_checked_with_sha256sum(conn: Conn, observer: Conn, tmp_path: Path) -> None:
    names = [f"10A {end}  end 5 1" for end in LINE_ENDS]
    for name in names:
        write_class(observer, name, [text({name: "\\ 'x' \" $HOME"}), *marks(41)])
    (tmp_path / "register").write_bytes(exported(conn))
    script = """
set -e
for number in $(seq 2 "$1"); do
    sed -n "${number}p" register | cut -d ' ' -f 2
    { printf 'entry\\0'; sed -n "${number}p" register | cut -d ' ' -f 3- | tr -d '\\n'; } \
        | sha256sum | cut -d ' ' -f 1
done
"""
    count = 2 * len(names)
    run = subprocess.run(
        ["bash", "-c", script, "bash", str(count + 1)],
        cwd=tmp_path,
        env=os.environ | {"LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=TIME_LIMIT,
    )
    assert run.returncode == 0, run.stderr
    lines = run.stdout.split()
    assert len(lines) == 2 * count
    assert lines[::2] == lines[1::2]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("UPDATE register_entries SET payload = '{\"mark\": 99}' WHERE seq = 2", BROKEN),
        ("UPDATE register_entries SET entry_hash = sha256(entry_hash) WHERE seq = 2", BROKEN),
        ("UPDATE register_entries SET entry_hash = substr(entry_hash, 2) WHERE seq = 2", BROKEN),
        ("UPDATE register_entries SET entry_hash = '' WHERE seq = 5", BROKEN),
        ("UPDATE register_entries SET prev_hash = entry_hash WHERE seq = 4", BROKEN),
        ("UPDATE register_entries SET prev_hash = '' WHERE seq = 1", BROKEN),
        ("UPDATE register_entries SET seq = 9 WHERE seq = 4", BROKEN),
        ("UPDATE register_entries SET stream = '10C' WHERE stream = '10A' AND seq = 5", BROKEN),
        ("UPDATE register_entries SET stream = '' WHERE stream = '10A' AND seq = 5", BROKEN),
        ("DELETE FROM register_entries WHERE seq = 3", BROKEN),
        ("DELETE FROM register_entries WHERE seq = 5", BROKEN),
        ("DELETE FROM register_entries WHERE stream = '10A'", BROKEN),
        ("DELETE FROM register_entries", BROKEN),
        ("UPDATE register_anchors SET signature = '' WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET signature = signature || '\\x00' WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET head_hash = '' WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET seq = -3 WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET seq = 4 WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET at = E'\\nend 7 3' WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET key_id = '0123456789abcdef' WHERE seq = 3", BROKEN),
        ("UPDATE register_anchors SET stream = '10C' WHERE seq = 3", BROKEN),
        ("DELETE FROM register_anchors WHERE stream = '10B'", COULD_NOT_CHECK),
        ("DELETE FROM register_anchors", COULD_NOT_CHECK),
        ("UPDATE register_heads SET seq = 9, head_hash = '' WHERE stream = '10A'", VERIFIED),
        ("DELETE FROM register_heads", VERIFIED),
        ("INSERT INTO register_heads VALUES ('10C', 5, sha256('x'))", VERIFIED),
    ],
)
def test_a_register_that_was_tampered_with_is_exported_as_it_is(
    conn: Conn, observer: Conn, verifier: Verifier, key: Key, change: Any, code: int
) -> None:
    write_two_classes(observer, key)
    before = exported(conn)
    assert before == honest_export(key)
    assert observer.execute(change).rowcount > 0
    data = exported(conn)
    assert data == as_stored(observer)
    assert (data == before) is (code == VERIFIED)
    assert verifier.code(data, key) == code


@pytest.mark.parametrize(
    ("table", "column", "value"),
    [
        pytest.param("entries", "payload", '{"Quist":41.625}', id="mark with a fraction"),
        pytest.param("entries", "payload", '{"Quist":[41.0]}', id="mark 41.0"),
        pytest.param("entries", "payload", '{"Quist":9007199254740992}', id="number too large"),
        pytest.param("entries", "payload", '{"Quist":1e5000}', id="number of 5001 digits"),
        pytest.param("entries", "payload", nested(64, "[{}]".format, '"Quist"'), id="64 levels"),
        pytest.param("entries", "payload", nested(3000, "[{}]".format, "1"), id="3000 levels"),
        pytest.param("entries", "payload", text({"Quist": ZOE_IN_PARTS}), id="not in NFC"),
        pytest.param("entries", "payload", text({f"Quist{UNASSIGNED}": 1}), id="unassigned"),
        pytest.param("entries", "stream", ZOE_IN_PARTS, id="name not in NFC"),
        pytest.param("entries", "stream", UNASSIGNED, id="name with an unassigned character"),
        pytest.param("entries", "seq", 2**53, id="number of an entry too large"),
        pytest.param("anchors", "stream", ZOE_IN_PARTS, id="anchor of a name not in NFC"),
        pytest.param("anchors", "at", ZOE_IN_PARTS, id="time not in NFC"),
        pytest.param("anchors", "seq", 2**63 - 1, id="number in an anchor too large"),
        pytest.param("anchors", "seq", -(2**63), id="number in an anchor too small"),
        pytest.param("anchors", "key_id", "", id="empty key id"),
        pytest.param("anchors", "key_id", "0123456789abcde", id="key id of 15 digits"),
        pytest.param("anchors", "key_id", "0123456789abcdef0", id="key id of 17 digits"),
        pytest.param("anchors", "key_id", "0123456789ABCDEF", id="key id in capitals"),
        pytest.param("anchors", "key_id", "0123456789abcdeg", id="key id with another letter"),
        pytest.param("anchors", "key_id", "\u0660" * 16, id="key id with other digits"),
        pytest.param("anchors", "key_id", "0123456789abcdef\n", id="key id with a line end"),
        pytest.param("anchors", "key_id", "0123456789abcde\n", id="key id with a line end inside"),
    ],
)
def test_what_has_no_form_cannot_be_exported(
    conn: Conn, observer: Conn, key: Key, table: str, column: str, value: object
) -> None:
    write_two_classes(observer, key)
    observer.execute(
        sql.SQL("UPDATE {} SET {} = {} WHERE stream = '10A' AND seq = 5").format(
            sql.Identifier(f"register_{table}"),
            sql.Identifier(column),
            sql.SQL("%s::jsonb" if column == "payload" else "%s"),
        ),
        (value,),
    )
    target = io.BytesIO()
    with pytest.raises(CannotExport) as caught:
        export_register(conn, target)
    error = caught.value
    assert (error.stream, error.seq) == (
        value if column == "stream" else "10A",
        value if column == "seq" else 5,
    )
    assert not [secret for secret in ("Quist", "41.625") if secret in str(error)]
    assert conn.info.transaction_status is TransactionStatus.IDLE
    assert b"\nend " not in target.getvalue()
    observer.execute("DELETE FROM register_entries")
    observer.execute("DELETE FROM register_anchors")
    assert exported(conn) == export_of([], [])


def test_nothing_stored_can_add_a_line_to_the_file(
    conn: Conn, observer: Conn, verifier: Verifier, key: Key
) -> None:
    forged = "\n" + honest_export(key).decode()
    texts = [forged, *(f"10A{end}end 1 1{end}" for end in LINE_ENDS), '","seq":9}\nend 0 0\n']
    for value in texts:
        (head,) = write_class(observer, value, [text({value: [value]})])
        store(observer, anchor_for(key, value, head, at=value))
    data = exported(conn)
    assert data == as_stored(observer)
    assert data.count(b"\n") == 2 + 2 * len(texts)
    assert verifier.code(data, key) == VERIFIED
    for given_id in [forged, "0123456789abcdef " + "0" * 128 + " {}\nanchor 0123456789abcdef"]:
        observer.execute(
            "UPDATE register_anchors SET key_id = %s WHERE stream = %s", (given_id, forged)
        )
        target = io.BytesIO()
        with pytest.raises(CannotExport):
            export_register(conn, target)
        assert target.getvalue().count(b"\nregister-export") == 0
        assert b"anchor 0123456789abcdef" not in target.getvalue()
        assert data.startswith(target.getvalue())


def test_the_export_shows_one_moment(
    dsn: str, conn: Conn, observer: Conn, verifier: Verifier, key: Key
) -> None:
    write_two_classes(observer, key)
    moments = [as_stored(observer)]
    with psycopg.connect(dsn, autocommit=True) as other:
        other.execute("SET lock_timeout = '3s'")

        def others_append_and_anchor() -> None:
            for stream in ("10A", f"10B-{len(moments)}"):
                store(other, anchor_for(key, stream, append(other, stream, PAYLOAD)))
            moments.append(as_stored(observer))

        class Target(io.BytesIO):
            def write(self, data: Any, /) -> int:
                if len(moments) < 20:
                    others_append_and_anchor()
                return super().write(data)

        target = Target()
        interrupt(conn, others_append_and_anchor)
        export_register(conn, target)
    assert len(moments) > 3
    assert target.getvalue() in moments
    assert verifier.code(target.getvalue(), key) == VERIFIED


def test_the_export_refuses_a_connection_with_an_open_transaction(
    conn: Conn, observer: Conn, key: Key, tmp_path: Path
) -> None:
    write_two_classes(observer, key)
    add_by_hand(conn, "10C", *marks(99))
    target = io.BytesIO()
    with pytest.raises(RuntimeError):
        export_register(conn, target)
    with pytest.raises(RuntimeError):
        export_to_file(conn, tmp_path / "register")
    assert conn.info.transaction_status is TransactionStatus.INTRANS
    assert target.getvalue() == b""
    assert list(tmp_path.iterdir()) == []


def test_temporary_tables_change_nothing_in_the_export(
    conn: Conn, observer: Conn, key: Key
) -> None:
    write_two_classes(observer, key)
    expected = as_stored(observer)
    for table in ("register_entries", "register_anchors", "register_heads"):
        conn.execute(
            sql.SQL("CREATE TEMPORARY TABLE {table} (LIKE {table} INCLUDING ALL)").format(
                table=sql.Identifier(table)
            )
        )
    write_class(conn, "forged", marks(1))
    conn.commit()
    assert exported(conn) == expected


def test_the_memory_of_the_export_does_not_grow_with_the_register(dsn: str, observer: Conn) -> None:
    lines = chain("large", [text("x" * 2_500)] * 12_000)
    with (
        observer.transaction(),
        observer.cursor() as cursor,
        cursor.copy("COPY register_entries FROM STDIN") as copy,
    ):
        last = bytes(32)
        for seq, line in enumerate(lines, 1):
            entry_hash = bytes.fromhex(hash_in(line))
            copy.write_row(("large", seq, text("x" * 2_500), last, entry_hash))
            last = entry_hash
    script = """
import hashlib, io, os
import psycopg
from training.day05.export import export_register

class Target(io.RawIOBase):
    def __init__(self):
        self.seen = hashlib.sha256()
    def writable(self):
        return True
    def write(self, data):
        self.seen.update(data)
        return len(data)

with psycopg.connect(os.environ["REGISTER_DSN"]) as conn:
    before = peak()
    target = Target()
    export_register(conn, target)
    print(target.seen.hexdigest(), peak() - before)
"""
    run = in_a_new_process(
        "-c",
        MEMORY_SCRIPT + script,
        python_options=(),
        environment=os.environ | {"REGISTER_DSN": dsn},
    )
    assert run.returncode == 0, run.stderr
    seen, kilobytes = run.stdout.split()
    assert seen.decode() == hashlib.sha256(export_of(lines, [])).hexdigest()
    assert int(kilobytes) < 25_000


@pytest.mark.parametrize("older", [None, b"an older export\n"], ids=["no file", "older file"])
@pytest.mark.parametrize("reason", ["an entry", "an anchor", "the connection"])
def test_an_export_that_fails_leaves_the_older_file(
    dsn: str, observer: Conn, key: Key, tmp_path: Path, older: bytes | None, reason: str
) -> None:
    write_two_classes(observer, key)
    whole = as_stored(observer)
    path = tmp_path / "register"
    if older is not None:
        path.write_bytes(older)

    def content() -> bytes | None:
        return path.read_bytes() if path.exists() else None

    seen: list[bytes | None] = []
    with psycopg.connect(dsn) as conn:
        pid = conn.info.backend_pid

        def look() -> None:
            seen.append(content())
            if reason == "the connection":
                observer.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))

        if reason == "an entry":
            observer.execute("UPDATE register_entries SET payload = '41.5' WHERE stream = '10B'")
        if reason == "an anchor":
            observer.execute("UPDATE register_anchors SET key_id = '' WHERE stream = '10B'")
        interrupt(conn, look)
        expected = errors.OperationalError if reason == "the connection" else CannotExport
        with pytest.raises(expected):
            export_to_file(conn, path)
    assert set(seen) == {older}
    assert content() == older
    assert list(tmp_path.iterdir()) == ([] if older is None else [path])
    if reason == "an entry":
        return

    observer.execute("UPDATE register_anchors SET key_id = %s", (key_id(key),))
    seen.clear()
    handle = path.open("rb") if older is not None else None
    with psycopg.connect(dsn) as conn:
        interrupt(conn, lambda: seen.append(content()))
        export_to_file(conn, path)
        assert conn.info.transaction_status is TransactionStatus.IDLE
    assert set(seen) == {older}
    assert content() == whole
    assert list(tmp_path.iterdir()) == [path]
    if handle is not None:
        with handle:
            assert handle.read() == older
