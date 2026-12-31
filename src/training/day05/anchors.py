"""A5.3 · Signed notes of where every class stood, and a check that insists on them."""

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Final, NoReturn

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from training.day02.transactions import Conn, run_with_retry
from training.day05.canonical import JsonValue, NotCanonicalisable, canonical_json
from training.day05.register import (
    USE_OUR_OWN_TABLES,
    ChainBroken,
    Head,
    UnknownStream,
    streams_in,
    verify,
)
from training.day05.trusted_keys import (
    TIME,
    PublicKey,
    PublicKeys,
    TrustedKey,
    counts_at,
    read_time,
    signature_problem,
)

PURPOSE: Final = b"anchor"
PRIVATE_KEY: Final = "ANCHOR_PRIVATE_KEY"
PUBLIC_KEYS: Final = "ANCHOR_PUBLIC_KEYS"
HASH_BYTES: Final = 32
SIGNATURE_BYTES: Final = 64
SIGNATURE_NOBODY_MADE: Final = b"\x01" + bytes(SIGNATURE_BYTES - 1)

_ONE_KEY = re.compile(r"[0-9a-fA-F]{64}")
_KEY_AND_PERIOD = rf"[0-9a-fA-F]{{64}}(@({TIME})?/({TIME})?)?"
_KEYS = re.compile(rf"{_KEY_AND_PERIOD}(,{_KEY_AND_PERIOD})*")
_KEY_ID = re.compile(r"[0-9a-f]{16}")
_TIME = re.compile(TIME)

READ_ANCHORS: Final = """
SELECT stream, seq, head_hash, at, key_id, signature FROM register_anchors ORDER BY anchor_id
"""

STORE_ANCHOR: Final = """
INSERT INTO register_anchors (stream, seq, head_hash, at, key_id, signature)
VALUES (%s, %s, %s, %s, %s, %s)
"""


@dataclass(frozen=True, slots=True)
class Anchor:
    stream: str
    seq: int
    head_hash: bytes
    at: str
    key_id: str
    signature: bytes


class AnchorRejected(ChainBroken):
    pass


@dataclass(frozen=True, slots=True)
class Checked:
    head: Head
    anchored: int
    relies_on_a_retired_key: bool = False


@dataclass(frozen=True, slots=True)
class AnchorRun:
    made: list[Anchor]
    good: list[Anchor]
    refused: dict[str, ChainBroken]


class Signer:
    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private_key = private_key
        self.public_key = private_key.public_key()
        self.key_id = key_id_of(self.public_key)

    def __repr__(self) -> str:
        return f"Signer(key_id={self.key_id!r})"

    def __reduce__(self) -> NoReturn:
        raise TypeError("a Signer holds a private key and cannot be pickled")

    def sign(self, stream: str, head: Head, at: datetime) -> Anchor:
        if head.seq < 1 or len(head.entry_hash) != HASH_BYTES:
            raise ValueError("there is no entry with this number and hash to anchor")
        at_text = in_utc(at)
        statement = _statement(stream, head.seq, head.entry_hash, at_text)
        signature = self.sign_statement(PURPOSE, statement)
        return Anchor(stream, head.seq, head.entry_hash, at_text, self.key_id, signature)

    def sign_statement(self, purpose: bytes, statement: JsonValue) -> bytes:
        return self._private_key.sign(message_for(purpose, statement))


def in_utc(at: datetime) -> str:
    if at.utcoffset() is None:
        raise ValueError("the time of an anchor needs a zone")
    return at.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def message_for(purpose: bytes, statement: JsonValue) -> bytes:
    return purpose + b"\x00" + canonical_json(statement)


def key_id_of(public_key: Ed25519PublicKey) -> str:
    return hashlib.sha256(public_key.public_bytes_raw()).hexdigest()[:16]


def signer_from_environment() -> Signer:
    if not _environment_matches(PRIVATE_KEY, _ONE_KEY):
        raise ValueError(f"{PRIVATE_KEY} must be set to 64 hex digits")
    return Signer(Ed25519PrivateKey.from_private_bytes(bytes.fromhex(os.environ[PRIVATE_KEY])))


def public_keys_from_environment() -> dict[str, PublicKey]:
    return public_keys_in(PUBLIC_KEYS)


def public_keys_in(variable: str) -> dict[str, PublicKey]:
    if not _environment_matches(variable, _KEYS):
        raise ValueError(f"{variable} must be set to keys of 64 hex digits, with commas between")
    keys: dict[str, PublicKey] = {}
    for text in os.environ[variable].split(","):
        digits, _, period = text.partition("@")
        public_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(digits))
        if _accepts_what_nobody_signed(public_key):
            raise ValueError(f"{variable} has a key that accepts signatures nobody made")
        key = _with_period(public_key, period, variable) if period else public_key
        if keys.setdefault(key_id_of(public_key), key) != key:
            raise ValueError(f"{variable} has a key with two different periods")
    return keys


def as_text(key: PublicKey) -> str:
    if isinstance(key, Ed25519PublicKey):
        return key.public_bytes_raw().hex()
    first, last = (in_utc(end) if end else "" for end in (key.valid_from, key.valid_until))
    return f"{key.public_bytes_raw().hex()}@{first}/{last}"


def with_an_end(key: PublicKey, now: datetime, end: datetime) -> PublicKey:
    if not counts_at(key, now):
        return key
    if isinstance(key, Ed25519PublicKey):
        return TrustedKey(key, None, end)
    return TrustedKey(key.public_key, key.valid_from, min(key.valid_until or end, end))


def anchors_in(conn: Conn) -> list[Anchor]:
    def work(conn: Conn) -> list[Anchor]:
        conn.execute(USE_OUR_OWN_TABLES)
        return [Anchor(*row) for row in conn.execute(READ_ANCHORS)]

    return run_with_retry(conn, work, isolation="REPEATABLE READ")


def utc_now() -> datetime:
    return datetime.now(UTC)


def check_all(
    conn: Conn,
    anchors: Iterable[Anchor],
    keys: PublicKeys,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> dict[str, Checked | ChainBroken]:
    return {stream: result for stream, result, _ in _check_each(conn, anchors, keys, clock)}


def anchor_all(
    conn: Conn,
    signer: Signer,
    keys: PublicKeys,
    *,
    clock: Callable[[], datetime] = utc_now,
    elsewhere: Iterable[Anchor] = (),
) -> AnchorRun:
    if signer.key_id not in keys:
        raise ValueError(f"the key {signer.key_id} is not among the public keys")
    run = AnchorRun([], [], {})
    for stream, result, anchors in _check_each(conn, [*anchors_in(conn), *elsewhere], keys, clock):
        if isinstance(result, ChainBroken):
            run.refused[stream] = result
            continue
        run.good.extend(anchors)
        if result.head.seq > result.anchored or result.relies_on_a_retired_key:
            anchor = signer.sign(stream, result.head, clock())
            if problem := _problem_with(anchor, keys):
                raise ValueError(f"{stream} is not anchored: {problem}")
            _store(conn, anchor)
            run.made.append(anchor)
            run.good.append(anchor)
    return run


def write_witness(path: Path, anchors: Iterable[Anchor]) -> None:
    lines = list(dict.fromkeys(anchor_line(anchor) for anchor in anchors))
    try:
        with _locked(path, os.O_RDWR | (os.O_CREAT if lines else 0), fcntl.LOCK_EX) as file:
            there = set(_undamaged_lines(file.read()))
            size = file.tell()
            try:
                file.write(b"".join(line for line in lines if line not in there))
                file.flush()
                os.fsync(file.fileno())
            except OSError:
                file.truncate(size)
                raise
    except FileNotFoundError:
        if lines:
            raise
        return
    _sync_folder(path.parent)


def read_witness(path: Path) -> list[Anchor]:
    with _locked(path, os.O_RDONLY, fcntl.LOCK_SH) as file:
        lines = _undamaged_lines(file.read())
    if not lines:
        raise ValueError(f"the witness {path} is empty")
    return [read_anchor_line(line) for line in lines]


def _statement(stream: str, seq: int, head_hash: bytes, at: str) -> JsonValue:
    return {"stream": stream, "seq": seq, "head": head_hash.hex(), "at": at}


def _problem_with(anchor: Anchor, keys: PublicKeys) -> str | None:
    key = keys.get(anchor.key_id)
    if key is None:
        return "its anchor is signed with a key that is not known"
    if anchor.seq < 1 or len(anchor.head_hash) != HASH_BYTES:
        return "its anchor is about an entry that cannot exist"
    try:
        statement = _statement(anchor.stream, anchor.seq, anchor.head_hash, anchor.at)
        message = message_for(PURPOSE, statement)
    except NotCanonicalisable:
        return "its anchor has a signature that does not fit"
    problem = signature_problem(key, anchor.at, anchor.signature, message)
    return problem and f"its anchor {problem}"


def _heads_from(stream: str, anchors: list[Anchor], keys: PublicKeys) -> dict[int, bytes]:
    known: dict[int, bytes] = {}
    problems: dict[int, str] = {}
    for anchor in anchors:
        if problem := _problem_with(anchor, keys):
            problems[anchor.seq] = problem
        elif known.setdefault(anchor.seq, anchor.head_hash) != anchor.head_hash:
            problems[anchor.seq] = "two good anchors name different hashes"
    if problems:
        lowest = min(problems)
        raise AnchorRejected(stream, lowest, problems[lowest])
    return known


def _check_each(
    conn: Conn,
    anchors: Iterable[Anchor],
    keys: PublicKeys,
    clock: Callable[[], datetime],
) -> Iterator[tuple[str, Checked | ChainBroken, list[Anchor]]]:
    by_stream: dict[str, list[Anchor]] = {stream: [] for stream in streams_in(conn)}
    for anchor in dict.fromkeys(anchors):
        by_stream.setdefault(anchor.stream, []).append(anchor)
    for stream, theirs in by_stream.items():
        try:
            known = _heads_from(stream, theirs, keys)
            head = verify(conn, stream, known=known)
        except ChainBroken as broken:
            yield stream, broken, theirs
        except UnknownStream:
            yield stream, ChainBroken(stream, 1, "removed while the check was running"), theirs
        else:
            anchored = max(known, default=0)
            yield (
                stream,
                Checked(head, anchored, _is_retired(theirs, anchored, keys, clock)),
                theirs,
            )


def _is_retired(
    anchors: list[Anchor], seq: int, keys: PublicKeys, clock: Callable[[], datetime]
) -> bool:
    signed_by = [keys[anchor.key_id] for anchor in anchors if anchor.seq == seq]
    return bool(signed_by) and not any(counts_at(key, clock()) for key in signed_by)


def _with_period(public_key: Ed25519PublicKey, period: str, variable: str) -> TrustedKey:
    first, _, last = period.partition("/")
    try:
        return TrustedKey(
            public_key,
            read_time(first) if first else None,
            read_time(last) if last else None,
        )
    except ValueError as error:
        raise ValueError(f"{variable} has a period that cannot be: {error}") from None


def _store(conn: Conn, anchor: Anchor) -> None:
    def work(conn: Conn) -> None:
        conn.execute(USE_OUR_OWN_TABLES)
        conn.execute(
            STORE_ANCHOR,
            (
                anchor.stream,
                anchor.seq,
                anchor.head_hash,
                anchor.at,
                anchor.key_id,
                anchor.signature,
            ),
        )

    run_with_retry(conn, work, isolation="READ COMMITTED")


def _environment_matches(name: str, pattern: re.Pattern[str]) -> bool:
    return pattern.fullmatch(os.environ.get(name, "")) is not None


def _accepts_what_nobody_signed(key: Ed25519PublicKey) -> bool:
    for number in range(128):
        try:
            key.verify(SIGNATURE_NOBODY_MADE, number.to_bytes())
        except InvalidSignature:
            continue
        return True
    return False


def anchor_line(anchor: Anchor) -> bytes:
    members: dict[str, JsonValue] = {
        "stream": anchor.stream,
        "seq": anchor.seq,
        "head": anchor.head_hash.hex(),
        "at": anchor.at,
        "key": anchor.key_id,
        "signature": anchor.signature.hex(),
    }
    try:
        line = canonical_json(members) + b"\n"
    except NotCanonicalisable as exc:
        raise ValueError("an anchor without canonical form cannot go to a witness") from exc
    if read_anchor_line(line) != anchor:
        raise ValueError("this anchor cannot go to a witness")
    return line


def read_anchor_line(line: bytes) -> Anchor:
    try:
        members = json.loads(line)
        anchor = Anchor(
            stream=members["stream"],
            seq=members["seq"],
            head_hash=bytes.fromhex(members["head"]),
            at=members["at"],
            key_id=members["key"],
            signature=bytes.fromhex(members["signature"]),
        )
        is_exact = canonical_json(members) + b"\n" == line and len(members) == 6
        is_plausible = (
            type(anchor.stream) is str
            and type(anchor.seq) is int
            and anchor.seq >= 1
            and members["head"] == anchor.head_hash.hex()
            and len(anchor.head_hash) == HASH_BYTES
            and _TIME.fullmatch(anchor.at) is not None
            and _KEY_ID.fullmatch(anchor.key_id) is not None
            and members["signature"] == anchor.signature.hex()
            and len(anchor.signature) == SIGNATURE_BYTES
        )
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("the witness is damaged: a line is not an anchor") from exc
    if not (is_exact and is_plausible):
        raise ValueError("the witness is damaged: a line is not an anchor")
    return anchor


def _undamaged_lines(content: bytes) -> list[bytes]:
    lines: list[bytes] = re.findall(rb"[^\n]*\n|[^\n]+", content)
    for line in lines:
        read_anchor_line(line)
    return lines


@contextmanager
def _locked(path: Path, flags: int, lock: int) -> Iterator[BinaryIO]:
    descriptor = os.open(path, flags, 0o644)
    with os.fdopen(descriptor, "rb" if flags == os.O_RDONLY else "r+b") as file:
        fcntl.flock(file, lock)
        yield file


def _sync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
