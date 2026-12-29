"""A5.2 to A5.4 · A register of entries that vouch for each other."""

import hashlib
import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from training.day02.transactions import Conn, run_with_retry
from training.day05.canonical import JsonValue, NotCanonicalisable, canonical_json

GENESIS: Final = bytes(32)
ROWS_AT_A_TIME: Final = 1000
NOTHING_KNOWN: Final[Mapping[int, bytes]] = MappingProxyType({})

USE_OUR_OWN_TABLES: Final = """
SELECT set_config('search_path', quote_ident(current_schema()) || ', pg_temp', true)
"""

START_STREAM: Final = """
INSERT INTO register_heads (stream, seq, head_hash) VALUES (%s, 0, %s)
ON CONFLICT (stream) DO NOTHING
RETURNING stream
"""

LOCK_HEAD: Final = "SELECT seq, head_hash FROM register_heads WHERE stream = %s FOR UPDATE"

FIND_HEAD: Final = "SELECT seq, head_hash FROM register_heads WHERE stream = %s"

FIND_LAST_ENTRY: Final = """
SELECT seq, entry_hash FROM register_entries WHERE stream = %s ORDER BY seq DESC LIMIT 1
"""

STORE_ENTRY: Final = """
INSERT INTO register_entries (stream, seq, payload, prev_hash, entry_hash)
VALUES (%s, %s, %s::jsonb, %s, %s)
"""

MOVE_HEAD: Final = "UPDATE register_heads SET seq = %s, head_hash = %s WHERE stream = %s"

READ_ENTRIES: Final = """
SELECT seq, payload::text, prev_hash, entry_hash
  FROM register_entries
 WHERE stream = %s
 ORDER BY seq
"""

FIND_STREAMS: Final = """
SELECT stream FROM register_entries UNION SELECT stream FROM register_heads ORDER BY stream
"""


@dataclass(frozen=True, slots=True)
class Head:
    seq: int
    entry_hash: bytes


@dataclass(frozen=True, slots=True)
class StoredEntry:
    seq: int
    payload: str
    prev_hash: bytes
    entry_hash: bytes


class ChainBroken(Exception):
    def __init__(self, stream: str, seq: int, reason: str) -> None:
        super().__init__(f"{stream}, entry {seq}: {reason}")
        self.stream = stream
        self.seq = seq
        self.reason = reason


class UnknownStream(LookupError):
    pass


def hash_entry(stream: str, seq: int, prev_hash: bytes, payload: JsonValue) -> bytes:
    return hashlib.sha256(b"entry\x00" + _entry_bytes(stream, seq, prev_hash, payload)).digest()


def append(conn: Conn, stream: str, payload: JsonValue) -> Head:
    _entry_bytes(stream, 1, GENESIS, payload)
    if not stream.strip():
        raise ValueError("the name of the stream must not be blank")
    payload_text = canonical_json(payload).decode("utf-8")

    def work(conn: Conn) -> Head:
        conn.execute(USE_OUR_OWN_TABLES)
        is_new = conn.execute(START_STREAM, (stream, GENESIS)).fetchone() is not None
        head = _head(conn, LOCK_HEAD, stream)
        last = _head(conn, FIND_LAST_ENTRY, stream) or Head(0, GENESIS)
        _compare(stream, last, None if is_new else head)
        seq = last.seq + 1
        entry_hash = hash_entry(stream, seq, last.entry_hash, payload)
        conn.execute(STORE_ENTRY, (stream, seq, payload_text, last.entry_hash, entry_hash))
        conn.execute(MOVE_HEAD, (seq, entry_hash, stream))
        return Head(seq, entry_hash)

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def verify(conn: Conn, stream: str, *, known: Mapping[int, bytes] = NOTHING_KNOWN) -> Head:
    last_known = max(known, default=0)
    if any(seq < 1 for seq in known):
        raise ValueError("the numbers of known entries begin at 1")
    if not _can_be_stored(stream):
        if known:
            raise ChainBroken(stream, 1, f"{last_known} entries are known, there are none")
        raise UnknownStream(f"nothing can be stored for {stream!a}")

    def work(conn: Conn) -> Head:
        conn.execute(USE_OUR_OWN_TABLES)
        computed = Head(0, GENESIS)
        for entry in stored_entries(conn, stream):
            computed = _follow(stream, computed, entry)
            if known.get(computed.seq, computed.entry_hash) != computed.entry_hash:
                raise ChainBroken(
                    stream, computed.seq, "is not the entry that is known from before"
                )
        if computed.seq < last_known:
            raise ChainBroken(
                stream,
                computed.seq + 1,
                f"{last_known} entries are known from before, there are {computed.seq}",
            )
        head = _head(conn, FIND_HEAD, stream)
        if head is None and computed.seq == 0:
            raise UnknownStream(f"nothing is stored for {stream!a}")
        _compare(stream, computed, head)
        return computed

    return run_with_retry(conn, work, isolation="REPEATABLE READ")


def streams_in(conn: Conn) -> list[str]:
    def work(conn: Conn) -> list[str]:
        conn.execute(USE_OUR_OWN_TABLES)
        return [stream for (stream,) in conn.execute(FIND_STREAMS)]

    return run_with_retry(conn, work, isolation="REPEATABLE READ")


def verify_all(conn: Conn) -> dict[str, Head | ChainBroken]:
    results: dict[str, Head | ChainBroken] = {}
    for stream in streams_in(conn):
        try:
            results[stream] = verify(conn, stream)
        except ChainBroken as broken:
            results[stream] = broken
        except UnknownStream:
            results[stream] = ChainBroken(stream, 1, "removed while the check was running")
    return results


def _can_be_stored(stream: str) -> bool:
    try:
        return b"\0" not in stream.encode("utf-8")
    except UnicodeEncodeError:
        return False


def _entry_bytes(stream: str, seq: int, prev_hash: bytes, payload: JsonValue) -> bytes:
    return canonical_json(
        {"stream": stream, "seq": seq, "prev": prev_hash.hex(), "payload": payload}
    )


def _head(conn: Conn, query: str, stream: str) -> Head | None:
    row = conn.execute(query, (stream,)).fetchone()
    return None if row is None else Head(row[0], row[1])


def stored_entries(conn: Conn, stream: str) -> Iterator[StoredEntry]:
    with conn.cursor(name="register_entries_in_order") as cursor:
        cursor.itersize = ROWS_AT_A_TIME
        for row in cursor.execute(READ_ENTRIES, (stream,)):
            yield StoredEntry(*row)


def _follow(stream: str, before: Head, entry: StoredEntry) -> Head:
    expected = before.seq + 1
    if entry.seq != expected:
        raise ChainBroken(stream, expected, f"expected number {expected}, found {entry.seq}")
    if entry.prev_hash != before.entry_hash:
        raise ChainBroken(stream, entry.seq, "does not follow from the entry before")
    try:
        entry_hash = hash_entry(stream, entry.seq, entry.prev_hash, json.loads(entry.payload))
    except (NotCanonicalisable, ValueError, RecursionError) as exc:
        raise ChainBroken(stream, entry.seq, "has no canonical form") from exc
    if entry_hash != entry.entry_hash:
        raise ChainBroken(stream, entry.seq, "content does not match its recorded hash")
    return Head(entry.seq, entry_hash)


def _compare(stream: str, last: Head, head: Head | None) -> None:
    known = 0 if head is None else max(head.seq, 0)
    if known != last.seq or (head is not None and known == 0):
        first_unknown = min(known, last.seq) + 1
        raise ChainBroken(
            stream, first_unknown, f"the head knows {known} entries, there are {last.seq}"
        )
    if head is not None and head.entry_hash != last.entry_hash:
        raise ChainBroken(stream, last.seq, "the head has another hash than the last entry")
