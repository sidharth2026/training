"""A5.4 · Check a register export without any of our other code."""

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

VERIFIED: Final = 0
BROKEN: Final = 1
COULD_NOT_CHECK: Final = 2

FIRST_LINE: Final = b"register-export 1\n"
LARGEST_INTEGER: Final = 2**53 - 1
MOST_LEVELS: Final = 64
NO_ENTRY_BEFORE: Final = bytes(32)
SIGNATURE_NOBODY_MADE: Final = b"\x01" + bytes(63)

ENTRY_LINE = re.compile(rb"entry ([0-9a-f]{64}) (\{.*\})", re.DOTALL)
ANCHOR_LINE = re.compile(rb"anchor ([0-9a-f]{16}) ([0-9a-f]{128}) (\{.*\})", re.DOTALL)
END_LINE = re.compile(rb"end (0|[1-9][0-9]*) (0|[1-9][0-9]*)")
HASH = re.compile(r"[0-9a-f]{64}")
KEY = re.compile(r"[0-9a-fA-F]{64}")
SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F]")
PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]+")

type SignatureCheck = Callable[[bytes, bytes], bool]


class NotTheForm(Exception):
    pass


class CouldNotCheck(Exception):
    pass


@dataclass(slots=True)
class Stream:
    hashes: bytearray = field(default_factory=bytearray)
    last_hash: bytes = NO_ENTRY_BEFORE
    chain_is_whole: bool = True
    problems: dict[int, str] = field(default_factory=dict)
    anchored: int = 0

    @property
    def count(self) -> int:
        return len(self.hashes) // 32

    def add_problem(self, seq: int, reason: str) -> None:
        self.problems.setdefault(seq, reason)

    def follow(self, seq: int, prev: str, entry_hash: bytes, content: bytes) -> None:
        if not self.chain_is_whole:
            return
        expected = self.count + 1
        if seq != expected:
            self.chain_is_whole = False
            self.add_problem(expected, f"the entry that stands here has the number {seq}")
        elif prev != self.last_hash.hex():
            self.chain_is_whole = False
            self.add_problem(seq, "it does not follow from the entry before")
        elif hashlib.sha256(b"entry\x00" + content).digest() != entry_hash:
            self.chain_is_whole = False
            self.add_problem(seq, "its hash is wrong")
        else:
            self.hashes += entry_hash
            self.last_hash = entry_hash

    def compare(self, seq: int, head: str) -> None:
        if seq <= self.count:
            if self.hashes[32 * (seq - 1) : 32 * seq].hex() != head:
                self.add_problem(seq, "it is not the entry that was anchored")
        elif self.chain_is_whole:
            self.add_problem(self.count + 1, f"it is missing, although entry {seq} was anchored")


@dataclass(frozen=True, slots=True)
class Anchor:
    stream: str
    seq: int
    head: str
    key_id: str
    signature: bytes
    statement: bytes


@dataclass(slots=True)
class Export:
    streams: dict[str, Stream] = field(default_factory=dict)
    entries: int = 0
    anchors: list[Anchor] = field(default_factory=list)
    broken_lines: list[tuple[int, str]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)


def main(arguments: Sequence[str]) -> int:
    try:
        return _check(arguments)
    except CouldNotCheck as problem:
        print(f"could not check: {problem}")
    except Exception as error:
        print(f"could not check: something unexpected happened ({type(error).__name__!a})")
    return COULD_NOT_CHECK


def _check(arguments: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("file")
    parser.add_argument("--key", action="append", default=[], metavar="HEX")
    parser.add_argument("--earlier", action="append", default=[], metavar="FILE")
    try:
        options = parser.parse_args(arguments)
    except SystemExit:
        raise CouldNotCheck("the arguments are FILE [--key HEX]... [--earlier FILE]...") from None
    keys = _signature_checks(options.key)
    export = _read(options.file)
    earlier_anchors: list[Anchor] = []
    missing = list(export.missing)
    for path in options.earlier:
        try:
            earlier = _read(path)
        except CouldNotCheck as problem:
            missing.append(str(problem))
            continue
        if earlier.broken_lines or earlier.missing:
            missing.append(f"{path!a} is not a complete earlier export")
        else:
            earlier_anchors += earlier.anchors

    with_anchor = {anchor.stream for anchor in export.anchors}
    for anchor in [*export.anchors, *earlier_anchors]:
        _apply(anchor, export.streams, keys)
    broken = [f"broken, line {number}: {reason}" for number, reason in export.broken_lines]
    for name, stream in export.streams.items():
        if stream.problems:
            seq = min(stream.problems)
            broken.append(f"broken {_printed(name)}, entry {seq}: {stream.problems[seq]}")
    if broken:
        print("\n".join(broken))
        return BROKEN

    if export.entries == 0:
        missing.append("there is no entry")
    if not keys:
        missing.append("no public key was given")
    could_not = [f"could not check: {reason}" for reason in missing]
    could_not += [
        f"could not check {_printed(name)}: it has no anchor"
        for name in export.streams
        if name not in with_anchor
    ]
    if could_not:
        print("\n".join(could_not))
        return COULD_NOT_CHECK

    for name, stream in export.streams.items():
        print(f"verified {_printed(name)}: {stream.count} entries, {stream.anchored} anchored")
    return VERIFIED


def _signature_checks(keys: list[str]) -> dict[str, SignatureCheck]:
    checks: dict[str, SignatureCheck] = {}
    for text in keys:
        if KEY.fullmatch(text) is None:
            raise CouldNotCheck("a public key is 64 hex digits")
        raw = bytes.fromhex(text)
        check = _signature_check(raw)
        if any(check(SIGNATURE_NOBODY_MADE, bytes([number])) for number in range(16)):
            raise CouldNotCheck("a public key accepts signatures that nobody made")
        checks[hashlib.sha256(raw).hexdigest()[:16]] = check
    return checks


def _signature_check(raw_key: bytes) -> SignatureCheck:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        raise CouldNotCheck("the library cryptography is not installed") from None
    key = Ed25519PublicKey.from_public_bytes(raw_key)

    def check(signature: bytes, message: bytes) -> bool:
        try:
            key.verify(signature, message)
        except InvalidSignature:
            return False
        return True

    return check


def _apply(anchor: Anchor, streams: dict[str, Stream], keys: dict[str, SignatureCheck]) -> None:
    stream = streams.setdefault(anchor.stream, Stream())
    check = keys.get(anchor.key_id)
    if keys and check is None:
        stream.add_problem(anchor.seq, "its anchor is signed with a key that is not known")
    elif check and not check(anchor.signature, b"anchor\x00" + anchor.statement):
        stream.add_problem(anchor.seq, "its anchor has a wrong signature")
    else:
        stream.compare(anchor.seq, anchor.head)
        stream.anchored = max(stream.anchored, anchor.seq)


def _read(path: str) -> Export:
    export = Export()
    try:
        with open(path, "rb") as file:
            if file.readline() != FIRST_LINE:
                raise CouldNotCheck(f"{path!a} does not begin with the line register-export 1")
            last_stream: str | None = None
            has_ended = False
            for number, line in enumerate(file, start=2):
                if not line.endswith(b"\n"):
                    export.missing.append(f"{path!a} was cut off in its last line")
                    break
                try:
                    if has_ended:
                        raise NotTheForm("nothing may follow the end line")
                    if line.startswith(b"end "):
                        has_ended = True
                        _read_end(line[:-1], export, path)
                    elif line.startswith(b"anchor "):
                        export.anchors.append(_read_anchor(line[:-1]))
                    else:
                        last_stream = _read_entry(line[:-1], export, last_stream)
                except NotTheForm as problem:
                    export.broken_lines.append((number, str(problem)))
            if not has_ended:
                export.missing.append(f"{path!a} has no end line")
    except (OSError, ValueError) as error:
        raise CouldNotCheck(f"{path!a} cannot be read ({type(error).__name__})") from None
    return export


def _read_end(line: bytes, export: Export, path: str) -> None:
    numbers = END_LINE.fullmatch(line)
    if numbers is None:
        raise NotTheForm("this is not an end line")
    if numbers.groups() != (b"%d" % export.entries, b"%d" % len(export.anchors)):
        export.missing.append(f"{path!a} does not have as many lines as its end line says")


def _read_entry(line: bytes, export: Export, last_stream: str | None) -> str:
    parts = ENTRY_LINE.fullmatch(line)
    if parts is None:
        raise NotTheForm("this is not a line of the export")
    entry = _read_json(parts[2], {"stream", "seq", "prev", "payload"})
    name, seq, prev = entry["stream"], entry["seq"], entry["prev"]
    if type(name) is not str or type(seq) is not int or seq < 1 or not _is_hash(prev):
        raise NotTheForm("an entry has a member that cannot be right")
    if export.anchors:
        raise NotTheForm("an entry stands after an anchor")
    if name != last_stream and name in export.streams:
        raise NotTheForm("the entries of a class do not stand together")
    export.entries += 1
    stream = export.streams.setdefault(name, Stream())
    stream.follow(seq, prev, bytes.fromhex(parts[1].decode()), parts[2])
    return name


def _read_anchor(line: bytes) -> Anchor:
    parts = ANCHOR_LINE.fullmatch(line)
    if parts is None:
        raise NotTheForm("this is not a line of the export")
    statement = _read_json(parts[3], {"stream", "seq", "head", "at"})
    name, seq, head = statement["stream"], statement["seq"], statement["head"]
    if type(name) is not str or type(seq) is not int or seq < 1 or not _is_hash(head):
        raise NotTheForm("an anchor has a member that cannot be right")
    if type(statement["at"]) is not str:
        raise NotTheForm("an anchor has a time that is not text")
    signature = bytes.fromhex(parts[2].decode())
    return Anchor(name, seq, head, parts[1].decode(), signature, parts[3])


def _read_json(content: bytes, members: set[str]) -> dict[str, Any]:
    try:
        value = json.loads(
            content.decode("utf-8"),
            object_pairs_hook=_object_without_repeats,
            parse_int=_integer,
            parse_float=_no_such_number,
            parse_constant=_no_such_number,
        )
    except (ValueError, RecursionError):
        raise NotTheForm("this is not the JSON of the format") from None
    if content.count(b"{") + content.count(b"[") > MOST_LEVELS and _levels(value) > MOST_LEVELS:
        raise NotTheForm("the JSON has too many levels")
    if SURROGATE_ESCAPE.search(content) and _has_half_a_pair(value):
        raise NotTheForm("the JSON has half a character")
    if type(value) is not dict or value.keys() != members:
        raise NotTheForm("the JSON does not have the right members")
    return value


def _object_without_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise NotTheForm("the JSON has a member twice")
    return result


def _integer(digits: str) -> int:
    if len(digits) > 17 or abs(number := int(digits)) > LARGEST_INTEGER:
        raise NotTheForm("the JSON has a number that is too large")
    return number


def _no_such_number(_: str) -> None:
    raise NotTheForm("the JSON has a number that is not an integer")


def _levels(value: object) -> int:
    deepest = 0
    waiting = [(value, 1)]
    while waiting:
        item, level = waiting.pop()
        if isinstance(item, dict | list):
            deepest = max(deepest, level)
            inner = item.values() if isinstance(item, dict) else item
            waiting += [(one, level + 1) for one in inner]
    return deepest


def _has_half_a_pair(value: object) -> bool:
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, str) and any("\ud800" <= one <= "\udfff" for one in item):
            return True
        if isinstance(item, dict):
            waiting += [*item.keys(), *item.values()]
        elif isinstance(item, list):
            waiting += item
    return False


def _is_hash(value: object) -> bool:
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def _printed(name: str) -> str:
    return name if PLAIN_NAME.fullmatch(name) else json.dumps(name)


if __name__ == "__main__":
    try:
        exit_code = main(sys.argv[1:])
        sys.stdout.flush()
    except BaseException:
        exit_code = COULD_NOT_CHECK
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    sys.exit(exit_code)
