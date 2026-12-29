"""A5.4 · A second verifier, written from the page alone."""

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, NamedTuple, NoReturn

VERIFIED = 0
BROKEN = 1
COULD_NOT_CHECK = 2
RESULT_NAMES = {VERIFIED: "VERIFIED", BROKEN: "BROKEN", COULD_NOT_CHECK: "COULD NOT CHECK"}

FIRST_LINE = b"register-export 1\n"
ENTRY_LINE = re.compile(rb"entry ([0-9a-f]{64}) (\{.*\})", re.DOTALL)
ANCHOR_LINE = re.compile(rb"anchor ([0-9a-f]{16}) ([0-9a-f]{128}) (\{.*\})", re.DOTALL)
END_LINE = re.compile(rb"end (?:0|[1-9][0-9]*) (?:0|[1-9][0-9]*)")

HASH_TEXT = re.compile(r"[0-9a-f]{64}")
KEY_TEXT = re.compile(r"[0-9a-fA-F]{64}")
STRING_OR_BRACKET = re.compile(rb'"(?:[^"\\]++|\\.)*+"?|[\[\]{}]', re.DOTALL)
SURROGATE_ESCAPE = re.compile(rb"\\u[dD][89a-fA-F]")

ENTRY_MEMBERS = {"stream", "seq", "prev", "payload"}
ANCHOR_MEMBERS = {"stream", "seq", "head", "at"}
LARGEST_NUMBER = 2**53 - 1
LONGEST_NUMBER_TEXT = len(str(-LARGEST_NUMBER))
DEEPEST_LEVEL = 64
DIGEST_SIZE = 32
NO_ENTRY_BEFORE = bytes(DIGEST_SIZE)
LONGEST_LINE = 64 * 2**20
SKIPPED_PIECE = 2**20

SignatureCheck = Callable[[str, bytes, bytes], str | None]


class Fault(Exception):
    pass


class Obstacle(Exception):
    pass


class Entry(NamedTuple):
    claimed_digest: bytes
    text: bytes
    stream: str
    seq: int
    prev: bytes


class Anchor(NamedTuple):
    key_id: str
    signature: bytes
    text: bytes
    stream: str
    seq: int
    head: bytes


class Request(NamedTuple):
    file: str
    keys: list[bytes]
    earlier_files: list[str]


class Outcome(NamedTuple):
    code: int
    details: list[str]


@dataclass(slots=True)
class Stream:
    first_line: int
    first_index: int
    length: int = 0
    anchored: bool = False


def refuse_number(text: str) -> NoReturn:
    raise Fault("the JSON has a number that is not a plain integer")


def read_integer(text: str) -> int:
    if len(text) > LONGEST_NUMBER_TEXT or abs(int(text)) > LARGEST_NUMBER:
        raise Fault("the JSON has a number that is too large or too small")
    return int(text)


def read_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise Fault("the JSON has an object with the same member twice")
    return members


JSON_DECODER = json.JSONDecoder(
    object_pairs_hook=read_members,
    parse_float=refuse_number,
    parse_int=read_integer,
    parse_constant=refuse_number,
)


def refuse_deep_nesting(text: bytes) -> None:
    if text.count(b"{") + text.count(b"[") <= DEEPEST_LEVEL:
        return
    level = 0
    for match in STRING_OR_BRACKET.finditer(text):
        token = match[0]
        if token in (b"{", b"["):
            level += 1
            if level > DEEPEST_LEVEL:
                raise Fault("the JSON has more than 64 levels")
        elif token in (b"}", b"]"):
            level -= 1


def refuse_half_surrogate_pairs(text: bytes, value: dict[str, Any]) -> None:
    if SURROGATE_ESCAPE.search(text):
        try:
            json.dumps(value, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            raise Fault("the JSON has half a surrogate pair") from None


def read_object(text: bytes, expected_members: set[str]) -> dict[str, Any]:
    refuse_deep_nesting(text)
    try:
        value: dict[str, Any] = JSON_DECODER.decode(text.decode("utf-8"))
    except UnicodeDecodeError:
        raise Fault("the JSON is not UTF-8") from None
    except json.JSONDecodeError:
        raise Fault("the last part is not JSON") from None
    refuse_half_surrogate_pairs(text, value)
    if value.keys() != expected_members:
        raise Fault("the JSON object does not have exactly the members it must have")
    return value


def read_stream(value: Any) -> str:
    if not isinstance(value, str):
        raise Fault("stream is not text")
    return value


def read_seq(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise Fault("seq is not a number from 1")
    return value


def read_hash(value: Any, member: str) -> bytes:
    if not isinstance(value, str) or not HASH_TEXT.fullmatch(value):
        raise Fault(f"{member} is not 64 lowercase hex digits")
    return bytes.fromhex(value)


def read_entry(match: re.Match[bytes]) -> Entry:
    members = read_object(match[2], ENTRY_MEMBERS)
    return Entry(
        claimed_digest=bytes.fromhex(match[1].decode("ascii")),
        text=match[2],
        stream=read_stream(members["stream"]),
        seq=read_seq(members["seq"]),
        prev=read_hash(members["prev"], "prev"),
    )


def read_anchor(match: re.Match[bytes]) -> Anchor:
    members = read_object(match[3], ANCHOR_MEMBERS)
    if not isinstance(members["at"], str):
        raise Fault("at is not text")
    return Anchor(
        key_id=match[1].decode("ascii"),
        signature=bytes.fromhex(match[2].decode("ascii")),
        text=match[3],
        stream=read_stream(members["stream"]),
        seq=read_seq(members["seq"]),
        head=read_hash(members["head"], "head"),
    )


@dataclass
class Export:
    source: BinaryIO
    line: int = 0
    entry_count: int = 0
    anchor_count: int = 0
    missing: list[str] = field(default_factory=list)

    def complete_lines(self) -> Iterator[bytes]:
        while text := self.source.readline(LONGEST_LINE):
            if not text.endswith(b"\n"):
                self.skip_cut_off_line()
                self.missing.append("the last byte is not 0x0A, so the last line was cut off")
                return
            self.line += 1
            yield text[:-1]

    def skip_cut_off_line(self) -> None:
        while piece := self.source.readline(SKIPPED_PIECE):
            if piece.endswith(b"\n"):
                raise Obstacle(f"line {self.line + 1} is too long for this checker")

    def records(self) -> Iterator[Entry | Anchor]:
        if self.source.readline(len(FIRST_LINE)) != FIRST_LINE:
            raise Obstacle("the first line is not register-export 1")
        self.line = 1
        streams: set[str] = set()
        current_stream: str | None = None
        end_line: bytes | None = None
        for text in self.complete_lines():
            if end_line is not None:
                raise Fault("it stands after the end line")
            if match := ENTRY_LINE.fullmatch(text):
                if self.anchor_count:
                    raise Fault("an entry line stands after an anchor line")
                entry = read_entry(match)
                if entry.stream != current_stream:
                    if entry.stream in streams:
                        raise Fault("the entries of its stream do not stand together")
                    streams.add(entry.stream)
                    current_stream = entry.stream
                self.entry_count += 1
                yield entry
            elif match := ANCHOR_LINE.fullmatch(text):
                anchor = read_anchor(match)
                self.anchor_count += 1
                yield anchor
            elif END_LINE.fullmatch(text):
                end_line = text
            else:
                raise Fault("it does not have the form of an entry, anchor or end line")
        if end_line is None:
            self.missing.append("the end line is missing")
        elif end_line != b"end %d %d" % (self.entry_count, self.anchor_count):
            self.missing.append("the numbers in the end line are not the numbers of lines")


@dataclass
class Register:
    signature_fault: SignatureCheck
    digests: bytearray = field(default_factory=bytearray)
    streams: dict[str, Stream] = field(default_factory=dict)

    def digest_at(self, index: int) -> bytes:
        return bytes(self.digests[index * DIGEST_SIZE : (index + 1) * DIGEST_SIZE])

    def add(self, entry: Entry, line: int) -> None:
        index = len(self.digests) // DIGEST_SIZE
        stream = self.streams.get(entry.stream)
        if stream is None:
            stream = self.streams[entry.stream] = Stream(first_line=line, first_index=index)
        if entry.seq != stream.length + 1:
            raise Fault(f"seq is {entry.seq} where {stream.length + 1} must stand")
        if entry.prev != (self.digest_at(index - 1) if stream.length else NO_ENTRY_BEFORE):
            raise Fault("prev is not the hash of the entry before")
        digest = hashlib.sha256(b"entry\0" + entry.text).digest()
        if digest != entry.claimed_digest:
            raise Fault("the hash is not the hash of the entry")
        self.digests += digest
        stream.length += 1

    def anchor_fault(self, anchor: Anchor) -> str | None:
        signature_fault = self.signature_fault(
            anchor.key_id, anchor.signature, b"anchor\0" + anchor.text
        )
        if signature_fault:
            return signature_fault
        stream = self.streams.get(anchor.stream)
        if stream is None or anchor.seq > stream.length:
            return "the entry that the anchor names is not in the file"
        if self.digest_at(stream.first_index + anchor.seq - 1) != anchor.head:
            return "the entry that the anchor names has another hash in the file"
        return None

    def add_anchor(self, anchor: Anchor) -> None:
        if fault := self.anchor_fault(anchor):
            raise Fault(fault)
        self.streams[anchor.stream].anchored = True


def make_signature_check(keys: Sequence[bytes]) -> SignatureCheck:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys_by_id: dict[str, list[Ed25519PublicKey]] = {}
    for key in dict.fromkeys(keys):
        key_id = hashlib.sha256(key).hexdigest()[:16]
        keys_by_id.setdefault(key_id, []).append(Ed25519PublicKey.from_public_bytes(key))

    def signature_fault(key_id: str, signature: bytes, signed: bytes) -> str | None:
        if not keys_by_id:
            return None
        if key_id not in keys_by_id:
            return f"no given public key has the key id {key_id}"
        for key in keys_by_id[key_id]:
            try:
                key.verify(signature, signed)
            except InvalidSignature:
                continue
            return None
        return "the signature is not right"

    return signature_fault


def fault_in_earlier_export(path: str, register: Register) -> str | None:
    first_fault: str | None = None
    with open(path, "rb") as source:
        export = Export(source)
        try:
            for record in export.records():
                if first_fault is None and isinstance(record, Anchor):
                    fault = register.anchor_fault(record)
                    first_fault = fault and f"line {export.line}: {fault}"
        except Fault as fault_of_form:
            raise Obstacle(f"line {export.line}: {fault_of_form}") from None
    if export.missing:
        raise Obstacle(export.missing[0])
    return first_fault


def check(request: Request) -> Outcome:
    register = Register(make_signature_check(request.keys))
    try:
        with open(request.file, "rb") as source:
            export = Export(source)
            for record in export.records():
                if isinstance(record, Entry):
                    register.add(record, export.line)
                else:
                    register.add_anchor(record)
    except Fault as fault:
        return Outcome(BROKEN, [f"line {export.line}: {fault}"])
    except Obstacle as obstacle:
        return Outcome(COULD_NOT_CHECK, [str(obstacle)])
    except (OSError, ValueError):
        return Outcome(COULD_NOT_CHECK, ["the file cannot be read"])

    missing = list(export.missing)
    if not export.entry_count:
        missing.append("there is no entry")
    if not request.keys:
        missing.append("no public key was given, so no signature was checked")
    for stream in register.streams.values():
        if not stream.anchored:
            missing.append(f"the stream that begins on line {stream.first_line} has no anchor")
            break

    for number, path in enumerate(request.earlier_files, start=1):
        try:
            earlier_fault = fault_in_earlier_export(path, register)
        except Obstacle as obstacle:
            missing.append(f"earlier export {number} cannot be used: {obstacle}")
        except (OSError, ValueError):
            missing.append(f"earlier export {number} cannot be read")
        else:
            if earlier_fault:
                return Outcome(BROKEN, [f"earlier export {number}, {earlier_fault}"])

    if missing:
        return Outcome(COULD_NOT_CHECK, missing)
    return Outcome(
        VERIFIED,
        [
            f"entries: {export.entry_count}, streams: {len(register.streams)}, "
            f"anchors: {export.anchor_count}, earlier exports: {len(request.earlier_files)}"
        ],
    )


class RaisingParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def read_key(text: str) -> bytes:
    if not KEY_TEXT.fullmatch(text):
        raise ValueError(text)
    return bytes.fromhex(text)


def read_arguments(arguments: Sequence[str]) -> Request | None:
    parser = RaisingParser(prog="second_verifier.py", add_help=False, allow_abbrev=False)
    parser.add_argument("file")
    parser.add_argument("--key", action="append", default=[], type=read_key)
    parser.add_argument("--earlier", action="append", default=[])
    try:
        options = parser.parse_args(list(arguments))
    except ValueError:
        return None
    return Request(options.file, options.key, options.earlier)


def judge(arguments: Sequence[str]) -> Outcome:
    request = read_arguments(arguments)
    if request is None:
        usage = "usage: second_verifier.py FILE [--key HEX]... [--earlier FILE]..."
        return Outcome(COULD_NOT_CHECK, ["wrong arguments, no file was looked at", usage])
    try:
        return check(request)
    except ImportError:
        return Outcome(COULD_NOT_CHECK, ["the library cryptography cannot be imported"])


def main(arguments: Sequence[str]) -> int:
    try:
        outcome = judge(arguments)
    except BaseException:
        outcome = Outcome(COULD_NOT_CHECK, ["the checker itself failed"])
    try:
        print("\n  ".join([RESULT_NAMES[outcome.code], *outcome.details]), flush=True)
    except BaseException:
        return COULD_NOT_CHECK
    return outcome.code


if __name__ == "__main__":
    os._exit(main(sys.argv[1:]))
