"""A5.2: tests of the register, written from its brief by someone who did not write the code."""

import hashlib
import json
import os
import random
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Self

import psycopg
import pytest
from hypothesis import given, note, settings
from hypothesis import strategies as st
from psycopg import IsolationLevel, errors, sql
from psycopg.abc import Params
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow

from tests.day02.racing import release_together
from tests.day04.test_holds import WAIT_LIMIT, wait_until_blocked
from tests.day05.test_canonical import (
    VALUES_FOR_JSONB,
    in_a_list,
    in_an_object,
    nested,
    nfc,
    raw_texts,
)
from training.day02.transactions import Conn
from training.day05.canonical import JsonValue, NotCanonicalisable
from training.day05.register import (
    GENESIS,
    ChainBroken,
    Head,
    UnknownStream,
    append,
    hash_entry,
    verify,
    verify_all,
)
from training.day05.schema import allow_writing, create_tables

type Tables = tuple[list[TupleRow], list[TupleRow]]
type Wrap = Callable[[Any], Any]

ZOE = "Zo\u00eb"
ZOE_IN_PARTS = "Zoe\u0308"
UNASSIGNED = "\u0378"
PAYLOAD: JsonValue = {"student": ZOE, "mark": 41}
FIRST_MARKS = [41, 52, 63, 74, 85]
TOO_LONG_NAME = "".join(chr(n) for n in random.Random(5).choices(range(0x4E00, 0x9F00), k=3000))

READ_AND_ADD = {
    (table, column, privilege)
    for table, columns in {
        "register_entries": ["stream", "seq", "payload", "prev_hash", "entry_hash"],
        "register_heads": ["stream", "seq", "head_hash"],
    }.items()
    for column in columns
    for privilege in ("SELECT", "INSERT")
}
WRITING_RIGHTS = READ_AND_ADD | {
    ("register_heads", "seq", "UPDATE"),
    ("register_heads", "head_hash", "UPDATE"),
}

HEADS_THAT_DO_NOT_FIT = [
    pytest.param(statement, seq, id=name)
    for name, statement, seq in [
        ("missing", "DELETE FROM register_heads WHERE stream = '10A'", 1),
        ("number 0", "UPDATE register_heads SET seq = 0 WHERE stream = '10A'", 1),
        ("number -3", "UPDATE register_heads SET seq = -3 WHERE stream = '10A'", 1),
        (
            "of an empty class",
            "UPDATE register_heads SET seq = 0, head_hash = decode(repeat('00', 32), 'hex')"
            " WHERE stream = '10A'",
            1,
        ),
        ("number too small", "UPDATE register_heads SET seq = 3 WHERE stream = '10A'", 4),
        (
            "set back",
            "UPDATE register_heads h SET seq = e.seq, head_hash = e.entry_hash"
            " FROM register_entries e WHERE h.stream = '10A' AND e.stream = '10A' AND e.seq = 4",
            5,
        ),
        ("number too large", "UPDATE register_heads SET seq = 9 WHERE stream = '10A'", 6),
        (
            "largest number with a canonical form",
            "UPDATE register_heads SET seq = 9007199254740991 WHERE stream = '10A'",
            6,
        ),
        (
            "largest number of all",
            "UPDATE register_heads SET seq = 9223372036854775807 WHERE stream = '10A'",
            6,
        ),
        (
            "another hash",
            "UPDATE register_heads SET head_hash = sha256(head_hash) WHERE stream = '10A'",
            5,
        ),
        ("no hash", "UPDATE register_heads SET head_hash = '' WHERE stream = '10A'", 5),
        (
            "stray entry",
            "INSERT INTO register_entries SELECT stream, 8, payload, prev_hash, entry_hash"
            " FROM register_entries WHERE stream = '10A' AND seq = 5",
            6,
        ),
        (
            "last entries gone",
            "DELETE FROM register_entries WHERE stream = '10A' AND seq > 3",
            4,
        ),
        ("all entries gone", "DELETE FROM register_entries WHERE stream = '10A'", 1),
        (
            "all entries gone and the head of an empty class",
            "WITH gone AS (DELETE FROM register_entries WHERE stream = '10A')"
            " UPDATE register_heads SET seq = 0, head_hash = decode(repeat('00', 32), 'hex')"
            " WHERE stream = '10A'",
            1,
        ),
    ]
]


def marks(*values: int) -> list[str]:
    return [f'{{"mark":{value},"student":"{ZOE}"}}' for value in values]


def hash_by_hand(stream: str, seq: int, prev_hash: bytes, payload: str) -> bytes:
    prev = prev_hash.hex()
    written = f'{{"payload":{payload},"prev":"{prev}","seq":{seq},"stream":"{stream}"}}'
    return hashlib.sha256(b"entry\0" + written.encode()).digest()


def head_row(db: Conn, stream: str) -> Head:
    row = db.execute(
        "SELECT seq, head_hash FROM register_heads WHERE stream = %s", (stream,)
    ).fetchone()
    return Head(0, bytes(32)) if row is None else Head(*row)


def write_register(db: Conn, stream: str, payloads: list[str] | None = None) -> list[Head]:
    heads = [head_row(db, stream)]
    entries = []
    for payload in marks(*FIRST_MARKS) if payloads is None else payloads:
        seq, prev_hash = heads[-1].seq + 1, heads[-1].entry_hash
        heads.append(Head(seq, hash_by_hand(stream, seq, prev_hash, payload)))
        entries.append((stream, seq, payload, prev_hash, heads[-1].entry_hash))
    if entries:
        with db.transaction(), db.cursor() as cursor:
            cursor.execute(
                "INSERT INTO register_heads VALUES (%s, %s, %s) ON CONFLICT (stream)"
                " DO UPDATE SET seq = excluded.seq, head_hash = excluded.head_hash",
                (stream, heads[-1].seq, heads[-1].entry_hash),
            )
            cursor.executemany(
                "INSERT INTO register_entries VALUES (%s, %s, %s::jsonb, %s, %s)", entries
            )
    return heads[1:]


def add_by_hand(db: Conn, stream: str, payload: str) -> Head:
    return write_register(db, stream, [payload])[-1]


def clear(db: Conn) -> None:
    db.execute("DELETE FROM register_entries")
    db.execute("DELETE FROM register_heads")


def tables(db: Conn) -> Tables:
    return (
        db.execute(
            "SELECT stream, seq, payload::text, prev_hash, entry_hash"
            " FROM register_entries ORDER BY stream, seq"
        ).fetchall(),
        db.execute("SELECT stream, seq, head_hash FROM register_heads ORDER BY stream").fetchall(),
    )


def rights(db: Conn, role: str) -> set[TupleRow]:
    rows = db.execute(
        "SELECT c.relname, a.attname, p.privilege"
        " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0"
        " CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES',"
        " 'SELECT WITH GRANT OPTION', 'INSERT WITH GRANT OPTION',"
        " 'UPDATE WITH GRANT OPTION']) AS p(privilege)"
        " WHERE n.nspname = current_schema() AND c.relkind = 'r'"
        " AND has_column_privilege(%(role)s, c.oid, a.attnum, p.privilege)"
        " UNION ALL SELECT c.relname, '', p.privilege"
        " FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
        " CROSS JOIN unnest(ARRAY['DELETE', 'TRUNCATE', 'TRIGGER']) AS p(privilege)"
        " WHERE n.nspname = current_schema() AND c.relkind = 'r'"
        " AND has_table_privilege(%(role)s, c.oid, p.privilege)",
        {"role": role},
    ).fetchall()
    return set(rows)


def assert_names_its_place(error: ChainBroken, stream: str) -> None:
    assert error.stream == stream
    assert error.reason.strip()
    assert str(error) == f"{stream}, entry {error.seq}: {error.reason}"


def broken_at(conn: Conn, stream: str) -> int:
    with pytest.raises(ChainBroken) as caught:
        verify(conn, stream)
    reported = verify_all(conn)[stream]
    assert isinstance(reported, ChainBroken)
    for error in (caught.value, reported):
        assert_names_its_place(error, stream)
    assert reported.seq == caught.value.seq
    return int(reported.seq)


def behind[T](
    dsn: str,
    observer: Conn,
    rival: Conn,
    call: Callable[[Conn], T],
    *,
    meanwhile: Callable[[], object] = lambda: None,
    let_go: Callable[[], None] | None = None,
    prepare: Callable[[Conn], object] = lambda conn: None,
) -> T:
    def run() -> T:
        with psycopg.connect(dsn) as conn:
            prepare(conn)
            return call(conn)

    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(run)
        try:
            wait_until_blocked(observer, rival, waiting)
            meanwhile()
            (let_go or rival.commit)()
        finally:
            rival.rollback()
        return waiting.result(timeout=2 * WAIT_LIMIT)


def interrupt(conn: Conn, action: Callable[[], object]) -> None:
    class Interrupted(psycopg.Cursor[TupleRow]):
        def execute(
            self,
            query: Any,
            params: Params | None = None,
            *,
            prepare: bool | None = None,
            binary: bool | None = None,
        ) -> Self:
            super().execute(query, params, prepare=prepare, binary=binary)
            action()
            return self

    class InterruptedOnServer(psycopg.ServerCursor[TupleRow]):
        def execute(
            self,
            query: Any,
            params: Params | None = None,
            *,
            binary: bool | None = None,
            **kwargs: Any,
        ) -> Self:
            super().execute(query, params, binary=binary, **kwargs)
            action()
            return self

    conn.cursor_factory = Interrupted
    conn.server_cursor_factory = InterruptedOnServer


def test_twenty_appends_at_once_give_one_to_twenty_and_verify(dsn: str, observer: Conn) -> None:
    heads = release_together(dsn, 20, lambda conn, n: append(conn, "10A", {"mark": n}))
    assert sorted(head.seq for head in heads) == list(range(1, 21))
    entries, _ = tables(observer)
    assert {(row[1], row[4]) for row in entries} == {(head.seq, head.entry_hash) for head in heads}
    assert sorted(json.loads(row[2])["mark"] for row in entries) == list(range(20))
    assert verify(observer, "10A") == max(heads, key=lambda head: head.seq)


@pytest.mark.parametrize("already", [0, 2])
@pytest.mark.parametrize("ending", ["commit", "rollback"])
def test_an_append_waits_for_the_one_before_it_in_the_same_stream(
    dsn: str, observer: Conn, conn: Conn, already: int, ending: str
) -> None:
    write_register(observer, "10A", marks(*range(already)))
    add_by_hand(conn, "10A", *marks(99))
    let_go = conn.commit if ending == "commit" else conn.rollback
    head = behind(dsn, observer, conn, lambda c: append(c, "10A", PAYLOAD), let_go=let_go)
    assert head.seq == already + (2 if ending == "commit" else 1)
    assert verify(observer, "10A") == head


def test_appends_to_different_streams_do_not_wait_for_each_other(
    dsn: str, observer: Conn, conn: Conn
) -> None:
    write_register(observer, "10A")
    write_register(observer, "10B")
    conn.execute("SELECT 1 FROM register_heads WHERE stream = '10A' FOR UPDATE")

    def others_append() -> None:
        with psycopg.connect(dsn) as other:
            other.execute("SET lock_timeout = '3s'")
            other.commit()
            assert append(other, "10B", PAYLOAD).seq == 6
            assert append(other, "10C", PAYLOAD).seq == 1
            assert append(other, "10C", PAYLOAD).seq == 2
        assert head_row(observer, "10A").seq == 5

    head = behind(dsn, observer, conn, lambda c: append(c, "10A", PAYLOAD), meanwhile=others_append)
    assert head.seq == 6


def test_append_returns_the_head_that_verify_computes(conn: Conn, observer: Conn) -> None:
    for seq in range(1, 6):
        head = append(conn, "10A", {"student": ZOE, "mark": seq})
        assert type(head) is Head
        assert head.seq == seq
        assert verify(conn, "10A") == head
        assert head_row(observer, "10A") == head
    assert append(conn, "10B", None) == verify(conn, "10B")


def test_an_append_leaves_all_earlier_entries_as_they_are(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    write_register(observer, "10B")
    earlier, _ = tables(observer)
    append(conn, "10A", PAYLOAD)
    append(conn, "10C", PAYLOAD)
    later, _ = tables(observer)
    assert [row for row in later if row in earlier] == earlier
    assert [row[:2] for row in later if row not in earlier] == [("10A", 6), ("10C", 1)]


def test_every_accepted_payload_is_stored_as_it_was_hashed(conn: Conn) -> None:
    names = raw_texts(first="\x01").map(lambda text: nfc("10" + text))

    @settings(deadline=None, max_examples=60)
    @given(names, VALUES_FOR_JSONB)
    def check(stream: str, payload: Any) -> None:
        head = append(conn, stream, payload)
        assert verify(conn, stream) == head

    check()


def test_the_hash_of_a_known_entry(conn: Conn, observer: Conn) -> None:
    first = hashlib.sha256(
        b'entry\x00{"payload":{"mark":41,"student":"Zo\xc3\xab"},"prev":"'
        b"0000000000000000000000000000000000000000000000000000000000000000"
        b'","seq":1,"stream":"10A"}'
    ).digest()
    second = hashlib.sha256(
        b'entry\x00{"payload":null,"prev":"' + first.hex().encode() + b'","seq":2,"stream":"10A"}'
    ).digest()
    elsewhere = hashlib.sha256(
        b'entry\x00{"payload":[true,"\\""],"prev":"'
        + b"ab" * 32
        + b'","seq":9007199254740991,"stream":"10\\"\\n\xc3\xab"}'
    ).digest()
    assert bytes(32) == GENESIS
    assert hash_entry("10A", 1, GENESIS, {"student": ZOE, "mark": 41}) == first
    assert hash_entry("10A", 2, first, None) == second
    assert hash_entry('10"\n\u00eb', 2**53 - 1, b"\xab" * 32, [True, '"']) == elsewhere

    assert append(conn, "10A", {"student": ZOE, "mark": 41}) == Head(1, first)
    assert append(conn, "10A", None) == Head(2, second)
    entries, heads = tables(observer)
    assert [row[3:] for row in entries] == [(bytes(32), first), (first, second)]
    assert heads == [("10A", 2, second)]


@pytest.mark.parametrize(
    "change",
    [
        "stream = '10C'",
        "stream = '10a'",
        "stream = '10A '",
        "seq = seq + 5",
        "seq = 9223372036854775807 - seq",
        "payload = jsonb_set(payload, '{mark}', '99')",
        "payload = jsonb_set(payload, '{mark}', to_jsonb(payload ->> 'mark'))",
        "payload = jsonb_set(payload, '{mark}', 'true')",
        "payload = payload - 'student'",
        "payload = payload || '{\"note\": null}'",
        "payload = jsonb_build_array(payload)",
        "payload = to_jsonb(payload::text)",
        "payload = 'null'",
        "prev_hash = set_byte(prev_hash, 0, get_byte(prev_hash, 0) # 1)",
        "prev_hash = set_byte(prev_hash, 31, get_byte(prev_hash, 31) # 128)",
        "prev_hash = entry_hash",
        "prev_hash = ''",
        "entry_hash = set_byte(entry_hash, 0, get_byte(entry_hash, 0) # 1)",
        "entry_hash = set_byte(entry_hash, 31, get_byte(entry_hash, 31) # 128)",
        "entry_hash = prev_hash",
        "entry_hash = entry_hash || '\\x00'",
    ],
)
def test_changing_any_field_of_any_entry_is_found(conn: Conn, observer: Conn, change: str) -> None:
    for seq in (1, 3, 5):
        clear(observer)
        write_register(observer, "10A")
        untouched = write_register(observer, "10B")[-1]
        observer.execute(
            sql.SQL("UPDATE register_entries SET {} WHERE stream = '10A' AND seq = %s").format(
                sql.SQL(change)
            ),
            (seq,),
        )
        found = broken_at(conn, "10A")
        assert found == seq, f"entry {seq} was changed with {change}, but entry {found} was named"
        assert verify(conn, "10B") == untouched


@dataclass(frozen=True)
class Change:
    field: str
    seq: int
    value: Any


def changes(entries: list[TupleRow]) -> st.SearchStrategy[Change]:
    def of_entry(entry: TupleRow) -> st.SearchStrategy[Change]:
        stream, seq, payload_text, prev_hash, entry_hash = entry
        payload = json.loads(payload_text)

        def other_hashes(old: bytes) -> st.SearchStrategy[bytes]:
            def with_a_bit_changed(place: tuple[int, int]) -> bytes:
                return bytes(b ^ place[1] if n == place[0] else b for n, b in enumerate(old))

            return (
                st.tuples(st.integers(0, 31), st.integers(1, 255)).map(with_a_bit_changed)
                | st.binary(max_size=31)
                | st.binary(min_size=1, max_size=4).map(lambda more: old + more)
            )

        other_payloads = (
            VALUES_FOR_JSONB.map(lambda value: [value])
            | VALUES_FOR_JSONB.map(lambda value: {**payload, "note": value})
            | st.integers(1, 10**20).map(lambda more: {**payload, "mark": payload["mark"] + more})
            | st.floats(allow_nan=False, allow_infinity=False).map(lambda mark: {"mark": [mark]})
        )
        return st.one_of(
            raw_texts(first="\x01").map(lambda more: Change("stream", seq, f"{stream}-{more}")),
            st.just(Change("stream", seq, "10B")),
            (st.integers(1, 9) | st.integers(1, 2**62)).map(
                lambda more: Change("seq", seq, seq + more)
            ),
            st.integers(1, 9).map(lambda less: Change("seq", seq, seq - less)),
            other_payloads.map(lambda value: Change("payload", seq, json.dumps(value))),
            other_hashes(prev_hash).map(lambda value: Change("prev_hash", seq, value)),
            other_hashes(entry_hash).map(lambda value: Change("entry_hash", seq, value)),
        )

    return st.sampled_from(entries).flatmap(of_entry)


def test_a_random_change_to_a_random_field_is_found(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    entries, _ = tables(observer)

    @settings(deadline=None, max_examples=80)
    @given(changes(entries))
    def check(change: Change) -> None:
        clear(observer)
        write_register(observer, "10B", marks(1, 2))
        write_register(observer, "10A")
        original = tables(observer)
        what = f"{change.field} of entry {change.seq} was changed to {change.value!r}"
        note(what)
        value = sql.SQL("%s::jsonb" if change.field == "payload" else "%s")
        update = sql.SQL("UPDATE register_entries SET {} = {} WHERE stream = '10A' AND seq = %s")
        try:
            observer.execute(
                update.format(sql.Identifier(change.field), value), (change.value, change.seq)
            )
        except (errors.CheckViolation, errors.UniqueViolation):
            assert change.field in ("stream", "seq"), what
            assert tables(observer) == original, what
            return
        assert tables(observer) != original, what
        found = broken_at(conn, "10A")
        assert found == change.seq, f"{what}, but entry {found} was named"

    check()


def test_the_table_refuses_a_number_below_one(observer: Conn) -> None:
    write_register(observer, "10A")
    for number in (0, -1):
        with pytest.raises(errors.CheckViolation):
            observer.execute("UPDATE register_entries SET seq = %s WHERE seq = 3", (number,))


@pytest.mark.parametrize(
    "payload",
    [
        '{"mark":41.0,"student":"Zo\u00eb"}',
        '{"mark":41.5,"student":"Zo\u00eb"}',
        '{"mark":9007199254740992,"student":"Zo\u00eb"}',
        '{"mark":-9007199254740992,"student":"Zo\u00eb"}',
        '{"mark":41,"student":"Zoe\u0308"}',
        '{"mark":41,"student":"\u0378"}',
        '{"Zoe\u0308":41}',
        '{"mark":[[{"a":0.0}]],"student":"Zo\u00eb"}',
        "41.0",
    ],
)
def test_a_mark_changed_to_a_value_without_canonical_form_is_found(
    conn: Conn, observer: Conn, payload: str
) -> None:
    write_register(observer, "10A", marks(52, 63, 41, 74, 85))
    observer.execute("UPDATE register_entries SET payload = %s::jsonb WHERE seq = 3", (payload,))
    assert broken_at(conn, "10A") == 3

    clear(observer)
    write_register(observer, "10A", [*marks(41, 52), payload, *marks(74, 85)])
    assert broken_at(conn, "10A") == 3


@pytest.mark.parametrize(
    "payload", ['{"Zo\u00eb Quist":41.625}', '{"a":{"Zo\u00eb Quist":"Expelle\u0301d 41.625"}}']
)
def test_the_reason_quotes_no_value_and_no_key_of_the_payload(
    conn: Conn, observer: Conn, payload: str
) -> None:
    write_register(observer, "10A")
    observer.execute("UPDATE register_entries SET payload = %s::jsonb WHERE seq = 3", (payload,))
    with pytest.raises(ChainBroken) as caught:
        verify(conn, "10A")
    reported = verify_all(conn)["10A"]
    for error in (caught.value, reported):
        assert not [secret for secret in ("Quist", "41.625", "xpell") if secret in str(error)]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("payload", "1e5000", id="number of 5001 digits"),
        pytest.param("payload", "-1e5000", id="negative number of 5001 digits"),
        pytest.param("payload", '{"mark":[1e131071]}', id="largest number"),
        pytest.param("payload", "1e-5000", id="smallest number"),
        pytest.param("payload", nested(64, "[{}]".format, "1"), id="64 levels"),
        pytest.param("payload", nested(64, '{{"a":{}}}'.format, "1"), id="64 levels of objects"),
        pytest.param("payload", nested(5000, "[{}]".format, "1"), id="5000 levels"),
        pytest.param("payload", json.dumps("x" * 3_000_000), id="long text"),
        pytest.param("stream", ZOE_IN_PARTS, id="name not in NFC"),
        pytest.param("stream", UNASSIGNED, id="name with an unassigned character"),
        pytest.param("stream", "", id="empty name"),
        pytest.param("stream", " \n", id="blank name"),
        pytest.param("stream", "10A\n10B, entry 1: %s {}", id="name that looks like a report"),
        pytest.param("seq", 2**63 - 1, id="largest seq"),
        pytest.param("prev_hash", b"", id="no previous hash"),
        pytest.param("entry_hash", b"\xff" * 1_000_000, id="long hash"),
    ],
)
def test_whatever_is_stored_verify_reports_it_as_broken(
    conn: Conn, observer: Conn, field: str, value: object
) -> None:
    write_register(observer, "10A", marks(41))
    healthy = write_register(observer, "10B")[-1]
    cast = sql.SQL("%s::jsonb" if field == "payload" else "%s")
    observer.execute(
        sql.SQL("UPDATE register_entries SET {} = {} WHERE stream = '10A'").format(
            sql.Identifier(field), cast
        ),
        (value,),
    )
    streams = {"10A", str(value)} if field == "stream" else {"10A"}
    for stream in streams:
        assert broken_at(conn, stream) == 1
    result = verify_all(conn)
    assert set(result) == streams | {"10B"}
    assert result["10B"] == healthy


@pytest.mark.parametrize("name", [ZOE_IN_PARTS, UNASSIGNED])
def test_a_class_whose_name_has_no_canonical_form_never_verifies(
    conn: Conn, observer: Conn, name: str
) -> None:
    write_register(observer, name)
    assert broken_at(conn, name) == 1


@pytest.mark.parametrize("seq", [1, 2, 4])
def test_an_edit_with_its_hash_recomputed_breaks_the_next_entry(
    conn: Conn, observer: Conn, seq: int
) -> None:
    heads = [Head(0, GENESIS), *write_register(observer, "10A")]
    (edited,) = marks(99)
    observer.execute(
        "UPDATE register_entries SET payload = %s::jsonb, entry_hash = %s WHERE seq = %s",
        (edited, hash_by_hand("10A", seq, heads[seq - 1].entry_hash, edited), seq),
    )
    assert broken_at(conn, "10A") == seq + 1


def test_an_edit_of_the_last_entry_with_its_hash_recomputed_does_not_fit_the_head(
    conn: Conn, observer: Conn
) -> None:
    heads = write_register(observer, "10A")
    (edited,) = marks(99)
    observer.execute(
        "UPDATE register_entries SET payload = %s::jsonb, entry_hash = %s WHERE seq = 5",
        (edited, hash_by_hand("10A", 5, heads[3].entry_hash, edited)),
    )
    assert broken_at(conn, "10A") == 5


@pytest.mark.parametrize("seq", [1, 2, 3, 4, 5])
def test_a_deleted_entry_is_found(conn: Conn, observer: Conn, seq: int) -> None:
    write_register(observer, "10A")
    observer.execute("DELETE FROM register_entries WHERE seq = %s", (seq,))
    assert broken_at(conn, "10A") == seq


@pytest.mark.parametrize("places", [(1, 2), (2, 3), (4, 5), (1, 5), (2, 4)])
def test_two_entries_that_changed_places_are_found(
    conn: Conn, observer: Conn, places: tuple[int, int]
) -> None:
    move = "UPDATE register_entries SET seq = %s WHERE seq = %s"
    write_register(observer, "10A")
    for step in [(99, places[0]), places, (places[1], 99)]:
        observer.execute(move, step)
    assert broken_at(conn, "10A") == places[0]

    clear(observer)
    write_register(observer, "10A")
    observer.execute(
        "UPDATE register_entries e SET payload = o.payload FROM register_entries o"
        " WHERE (e.seq, o.seq) IN ((%(a)s, %(b)s), (%(b)s, %(a)s))",
        {"a": places[0], "b": places[1]},
    )
    assert broken_at(conn, "10A") == places[0]


def test_two_classes_that_swapped_registers_are_found(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    write_register(observer, "10B", marks(1, 2, 3))
    untouched = write_register(observer, "10C")[-1]
    for table in ("register_entries", "register_heads"):
        for new, old in [("moving", "10A"), ("10A", "10B"), ("10B", "moving")]:
            observer.execute(
                sql.SQL("UPDATE {} SET stream = %s WHERE stream = %s").format(
                    sql.Identifier(table)
                ),
                (new, old),
            )
    assert (head_row(observer, "10A").seq, head_row(observer, "10B").seq) == (3, 5)
    assert broken_at(conn, "10A") == 1
    assert broken_at(conn, "10B") == 1
    assert verify(conn, "10C") == untouched


@pytest.mark.parametrize("heads_too", [False, True])
def test_an_entry_moved_to_another_class_is_found(
    conn: Conn, observer: Conn, heads_too: bool
) -> None:
    heads = write_register(observer, "10A")
    write_register(observer, "10B", marks(*FIRST_MARKS[:4]))
    observer.execute("UPDATE register_entries SET stream = '10B' WHERE stream = '10A' AND seq = 5")
    if heads_too:
        change = "UPDATE register_heads SET seq = %s, head_hash = %s WHERE stream = %s"
        observer.execute(change, (4, heads[3].entry_hash, "10A"))
        observer.execute(change, (5, heads[4].entry_hash, "10B"))
    else:
        assert broken_at(conn, "10A") == 5
    assert broken_at(conn, "10B") == 5


def test_the_only_entry_of_a_class_moved_to_a_new_class_is_found(
    conn: Conn, observer: Conn
) -> None:
    write_register(observer, "10A", marks(41))
    observer.execute("UPDATE register_entries SET stream = '10B'")
    assert broken_at(conn, "10A") == 1
    assert broken_at(conn, "10B") == 1
    observer.execute("UPDATE register_heads SET stream = '10B'")
    assert broken_at(conn, "10B") == 1


@pytest.mark.parametrize(("damage", "seq"), HEADS_THAT_DO_NOT_FIT)
def test_a_head_that_does_not_match_the_entries_is_found(
    conn: Conn, observer: Conn, damage: str, seq: int
) -> None:
    write_register(observer, "10A")
    untouched = write_register(observer, "10B")[-1]
    observer.execute(damage)
    assert broken_at(conn, "10A") == seq
    assert verify(conn, "10B") == untouched


def test_a_deleted_register_is_never_verified(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    observer.execute("DELETE FROM register_entries")
    assert broken_at(conn, "10A") == 1
    for seq, head_hash in [(0, GENESIS), (-1, GENESIS), (1, GENESIS), (0, b"")]:
        observer.execute("UPDATE register_heads SET seq = %s, head_hash = %s", (seq, head_hash))
        assert broken_at(conn, "10A") == 1
    observer.execute("DELETE FROM register_heads")
    with pytest.raises(UnknownStream):
        verify(conn, "10A")
    assert verify_all(conn) == {}


def test_an_unknown_stream_is_refused(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    refused = []
    impossible = ["10A\0", "\ud800", TOO_LONG_NAME]
    names = ["10B", "10a", "10A ", "", " ", ZOE_IN_PARTS, UNASSIGNED, *impossible]
    for name in names:
        try:
            verify(conn, name)
        except UnknownStream as unknown:
            assert isinstance(unknown, LookupError)
            refused.append(name)
    assert refused == names
    assert verify(conn, "10A").seq == 5


def test_verify_all_reports_every_stream(conn: Conn, observer: Conn) -> None:
    assert verify_all(conn) == {}
    healthy = {name: write_register(observer, name)[-1] for name in ("10A", "10C", "10F")}
    for name in ("10B", "10D", "10E", ZOE_IN_PARTS):
        write_register(observer, name)
    observer.execute("UPDATE register_entries SET payload = '0' WHERE stream = '10B' AND seq = 2")
    observer.execute("DELETE FROM register_heads WHERE stream = '10D'")
    observer.execute("DELETE FROM register_entries WHERE stream = '10E'")
    result = verify_all(conn)
    broken = {name: found for name, found in result.items() if isinstance(found, ChainBroken)}
    assert {name: found for name, found in result.items() if name not in broken} == healthy
    for name, error in broken.items():
        assert_names_its_place(error, name)
    assert {name: error.seq for name, error in broken.items()} == {
        "10B": 2,
        "10D": 1,
        "10E": 1,
        ZOE_IN_PARTS: 1,
    }


def test_the_writing_role_can_append_and_verify(writer: Conn, observer: Conn, role: str) -> None:
    write_register(observer, "10A")
    allow_writing(observer, role)
    assert writer.execute("SELECT current_user::text").fetchone() == (role,)
    old = append(writer, "10A", PAYLOAD)
    new = append(writer, "10B", PAYLOAD)
    assert (old.seq, new.seq) == (6, 1)
    assert verify(writer, "10A") == old
    assert verify_all(writer) == verify_all(observer) == {"10A": old, "10B": new}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE register_entries SET payload = '99'",
        "UPDATE register_entries SET entry_hash = entry_hash",
        "DELETE FROM register_entries",
        "TRUNCATE register_entries",
        "MERGE INTO register_entries e USING register_heads h ON e.stream = h.stream"
        " WHEN MATCHED THEN UPDATE SET payload = '99'",
        "MERGE INTO register_entries e USING register_heads h ON e.stream = h.stream"
        " WHEN MATCHED THEN DELETE",
        "INSERT INTO register_entries SELECT * FROM register_entries"
        " ON CONFLICT (stream, seq) DO UPDATE SET payload = '99'",
        "ALTER TABLE register_entries DROP COLUMN payload",
        "ALTER TABLE register_entries DISABLE TRIGGER ALL",
        "DROP TABLE register_entries",
        "UPDATE register_heads SET stream = '10B'",
        "DELETE FROM register_heads",
        "TRUNCATE register_heads",
        "MERGE INTO register_heads h USING register_entries e ON e.stream = h.stream AND e.seq = 1"
        " WHEN MATCHED THEN DELETE",
        "INSERT INTO register_heads SELECT * FROM register_heads"
        " ON CONFLICT (stream) DO UPDATE SET stream = '10B'",
    ],
)
def test_the_writing_role_cannot_change_or_remove_entries(
    writer: Conn, observer: Conn, statement: str
) -> None:
    write_register(observer, "10A")
    before = tables(observer)
    with pytest.raises(errors.InsufficientPrivilege):
        writer.execute(statement)
    assert tables(observer) == before


def test_the_writing_role_gains_nothing_with_a_grant_to_itself(
    writer: Conn, observer: Conn, role: str
) -> None:
    assert rights(observer, role) == WRITING_RIGHTS
    for table in ("register_entries", "register_heads"):
        writer.execute(
            sql.SQL("GRANT ALL ON {} TO {}").format(sql.Identifier(table), sql.Identifier(role))
        )
    assert rights(observer, role) == WRITING_RIGHTS


@pytest.mark.parametrize(
    "earlier",
    [
        ["GRANT ALL ON register_entries, register_heads TO {role}"],
        ["GRANT ALL ON register_entries, register_heads TO {role} WITH GRANT OPTION"],
        ["GRANT UPDATE (payload), REFERENCES (seq) ON register_entries TO {role}"],
        ["GRANT UPDATE (stream) ON register_heads TO {role}"],
        ["GRANT DELETE, TRUNCATE, TRIGGER ON register_heads TO {role}"],
        [
            "GRANT ALL ON register_entries TO {role} WITH GRANT OPTION",
            "SET ROLE {role}",
            "GRANT SELECT ON register_entries TO PUBLIC",
            "RESET ROLE",
        ],
    ],
)
def test_the_writing_role_keeps_no_earlier_right(
    observer: Conn, role: str, earlier: list[str]
) -> None:
    schema = "GRANT USAGE ON SCHEMA {schema} TO {role}"
    row = observer.execute("SELECT current_schema()").fetchone()
    assert row is not None
    for statement in [schema, *earlier]:
        observer.execute(
            sql.SQL(statement).format(role=sql.Identifier(role), schema=sql.Identifier(row[0]))
        )
    assert rights(observer, role) - WRITING_RIGHTS
    allow_writing(observer, role)
    assert rights(observer, role) == WRITING_RIGHTS


def test_temporary_tables_with_the_same_names_change_nothing(writer: Conn, observer: Conn) -> None:
    head = write_register(observer, "10A")[-1]
    for table in ("register_heads", "register_entries"):
        writer.execute(
            sql.SQL("CREATE TEMPORARY TABLE {table} (LIKE {table} INCLUDING ALL)").format(
                table=sql.Identifier(table)
            )
        )
    write_register(writer, "10A", marks(1, 2, 3))
    write_register(writer, "forged", marks(1))
    in_the_way = tables(writer)
    assert verify(writer, "10A") == head
    assert verify_all(writer) == {"10A": head}
    with pytest.raises(UnknownStream):
        verify(writer, "forged")
    assert append(writer, "10A", PAYLOAD).seq == 6
    assert append(writer, "10B", PAYLOAD).seq == 1
    assert tables(writer) == in_the_way
    assert [row[:2] for row in tables(observer)[1]] == [("10A", 6), ("10B", 1)]
    assert verify(observer, "10A") == verify(writer, "10A")


def test_temporary_tables_do_not_mislead_the_functions_of_the_schema(
    conn: Conn, observer: Conn, role: str
) -> None:
    conn.execute("CREATE TEMPORARY TABLE register_heads (LIKE register_heads)")
    conn.execute("CREATE TEMPORARY TABLE register_entries (LIKE register_entries)")
    conn.commit()
    observer.execute("DROP TABLE register_heads, register_entries")
    create_tables(conn)
    allow_writing(conn, role)
    conn.commit()
    assert tables(observer) == ([], [])
    assert rights(observer, role) == WRITING_RIGHTS


def test_the_functions_of_the_schema_work_in_the_transaction_of_the_caller(
    conn: Conn, observer: Conn, role: str
) -> None:
    write_register(observer, "10A")
    before = tables(observer)
    conn.execute("DROP TABLE register_heads, register_entries")
    create_tables(conn)
    allow_writing(conn, role)
    conn.rollback()
    assert tables(observer) == before
    assert rights(observer, role) == set()
    for _ in range(2):
        create_tables(conn)
        allow_writing(conn, role)
    conn.commit()
    assert tables(observer) == before
    assert rights(observer, role) == WRITING_RIGHTS


@pytest.mark.parametrize("connection", ["idle", "in a transaction", "closed"])
def test_what_has_no_canonical_form_is_refused_and_uses_no_number(
    dsn: str, observer: Conn, connection: str
) -> None:
    write_register(observer, "10A")
    before = tables(observer)
    unwritable: list[tuple[str, Any, str]] = [
        ("10A", {"student": ZOE, "mark": 41.5}, "$.payload.mark"),
        ("10A", 41.0, "$.payload"),
        ("10A", [1, {"a.b": 2**53}], '$.payload[1]["a.b"]'),
        ("10A", {1: 41}, "$.payload"),
        ("10A", {"student": ZOE_IN_PARTS}, "$.payload.student"),
        ("10A", {ZOE_IN_PARTS: 41}, "$.payload"),
        ("10A", [UNASSIGNED], "$.payload[0]"),
        ("10A", ["\ud800"], "$.payload[0]"),
        ("10A", (41,), "$.payload"),
        (ZOE_IN_PARTS, PAYLOAD, "$.stream"),
        (UNASSIGNED, PAYLOAD, "$.stream"),
        ("\ud800", PAYLOAD, "$.stream"),
    ]
    with psycopg.connect(dsn) as conn:
        if connection == "in a transaction":
            conn.execute("SELECT 1")
        elif connection == "closed":
            conn.close()
        for stream, payload, path in unwritable:
            with pytest.raises(NotCanonicalisable) as caught:
                append(conn, stream, payload)
            assert caught.value.path == path
            with pytest.raises(NotCanonicalisable) as caught:
                hash_entry(stream, 6, GENESIS, payload)
            assert caught.value.path == path
        for blank in ("", " ", "\t\n"):
            with pytest.raises(ValueError):
                append(conn, blank, PAYLOAD)
        assert tables(observer) == before
    assert append(observer, "10A", PAYLOAD).seq == 6
    assert verify_all(observer).keys() == {"10A"}


@pytest.mark.parametrize("already", [0, 5])
@pytest.mark.parametrize("payload", ["\0", {"\0": 41}, {"student": ["Zo\0"]}])
def test_an_append_that_fails_leaves_nothing_behind(
    conn: Conn, observer: Conn, payload: Any, already: int
) -> None:
    write_register(observer, "10A", marks(*range(already)))
    before = tables(observer)
    for stream, refused in [("10A", payload), ("10\0", PAYLOAD), (TOO_LONG_NAME, PAYLOAD)]:
        with pytest.raises(psycopg.Error):
            append(conn, stream, refused)
        assert tables(observer) == before
    assert append(conn, "10A", PAYLOAD).seq == already + 1
    assert verify_all(conn).keys() == {"10A"}


@pytest.mark.parametrize("autocommit", [False, True])
@pytest.mark.parametrize("table", ["register_heads", "register_entries"])
@pytest.mark.parametrize("already", [0, 5])
def test_an_append_that_fails_halfway_leaves_nothing_behind(
    conn: Conn, observer: Conn, table: str, already: int, autocommit: bool
) -> None:
    conn.autocommit = autocommit
    write_register(observer, "10A", marks(*range(already)))
    before = tables(observer)
    full = sql.Identifier(table)
    observer.execute(
        sql.SQL("ALTER TABLE {} ADD CONSTRAINT is_full CHECK (seq <= {})").format(full, already)
    )
    with pytest.raises(errors.CheckViolation):
        append(conn, "10A", PAYLOAD)
    assert tables(observer) == before
    observer.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT is_full").format(full))
    assert append(conn, "10A", PAYLOAD).seq == already + 1


@pytest.mark.parametrize(("wrap", "step"), [(in_a_list, "[0]"), (in_an_object, ".a")])
def test_a_payload_may_have_63_levels(conn: Conn, observer: Conn, wrap: Wrap, step: str) -> None:
    head = append(conn, "10A", nested(63, wrap, 41))
    assert head.seq == 1
    assert verify(conn, "10A") == head
    before = tables(observer)
    with pytest.raises(NotCanonicalisable) as caught:
        append(conn, "10A", nested(64, wrap, 41))
    assert caught.value.path == "$.payload" + step * 63
    assert tables(observer) == before


@pytest.mark.parametrize(("damage", "seq"), HEADS_THAT_DO_NOT_FIT)
def test_append_does_not_build_on_a_head_that_does_not_fit(
    conn: Conn, observer: Conn, damage: str, seq: int
) -> None:
    write_register(observer, "10A")
    write_register(observer, "10B")
    observer.execute(damage)
    before = tables(observer)
    with pytest.raises(ChainBroken) as caught:
        append(conn, "10A", PAYLOAD)
    assert_names_its_place(caught.value, "10A")
    assert caught.value.seq == seq
    assert tables(observer) == before
    assert append(conn, "10B", PAYLOAD).seq == 6


def isolation_of_the_session(conn: Conn) -> None:
    conn.execute("SET default_transaction_isolation = 'repeatable read'")
    conn.commit()


def isolation_of_the_connection(level: IsolationLevel, autocommit: bool) -> Callable[[Conn], None]:
    def prepare(conn: Conn) -> None:
        conn.autocommit = autocommit
        conn.isolation_level = level

    return prepare


@pytest.mark.parametrize(
    "prepare",
    [
        pytest.param(isolation_of_the_session, id="session"),
        *[
            pytest.param(
                isolation_of_the_connection(level, autocommit),
                id=f"{level.name}{'-autocommit' if autocommit else ''}",
            )
            for level in IsolationLevel
            for autocommit in (False, True)
        ],
    ],
)
def test_append_works_whatever_the_isolation_level_of_the_connection(
    dsn: str, observer: Conn, conn: Conn, prepare: Callable[[Conn], None]
) -> None:
    write_register(observer, "10A")
    observer.execute(
        "ALTER TABLE register_entries ADD CONSTRAINT isolation"
        " CHECK (current_setting('transaction_isolation') = 'read committed')"
    )
    add_by_hand(conn, "10A", *marks(99))
    head = behind(dsn, observer, conn, lambda c: append(c, "10A", PAYLOAD), prepare=prepare)
    assert head.seq == 7
    assert verify(observer, "10A") == head


@pytest.mark.parametrize("state", [TransactionStatus.INTRANS, TransactionStatus.INERROR])
@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda conn: append(conn, "10A", PAYLOAD), id="append"),
        pytest.param(lambda conn: verify(conn, "10A"), id="verify"),
        pytest.param(verify_all, id="verify_all"),
    ],
)
def test_a_connection_with_an_open_transaction_is_refused(
    conn: Conn, observer: Conn, call: Callable[[Conn], object], state: TransactionStatus
) -> None:
    write_register(observer, "10A")
    before = tables(observer)
    add_by_hand(conn, "10B", *marks(99))
    if state is TransactionStatus.INERROR:
        with pytest.raises(errors.DivisionByZero):
            conn.execute("SELECT 1 / 0")
    with pytest.raises(RuntimeError):
        call(conn)
    assert conn.info.transaction_status is state
    assert tables(observer) == before
    if state is TransactionStatus.INTRANS:
        conn.commit()
        assert head_row(observer, "10B").seq == 1


def verify_one(conn: Conn) -> object:
    return verify(conn, "10A")


def verify_every(conn: Conn) -> object:
    return verify_all(conn)["10A"]


CHECKS = [pytest.param(verify_one, id="verify"), pytest.param(verify_every, id="verify_all")]


@pytest.mark.parametrize("check", CHECKS)
def test_verify_raises_no_false_alarm_while_others_append(
    dsn: str, conn: Conn, observer: Conn, check: Callable[[Conn], object]
) -> None:
    heads = write_register(observer, "10A")
    with psycopg.connect(dsn) as other:
        other.execute("SET lock_timeout = '3s'")
        other.commit()
        interrupt(conn, lambda: heads.append(append(other, "10A", PAYLOAD)))
        found = check(conn)
    assert len(heads) > 5
    assert found in heads
    assert verify(observer, "10A") == heads[-1]


@pytest.mark.parametrize("table", ["register_heads", "register_entries"])
@pytest.mark.parametrize("check", CHECKS)
def test_verify_sees_the_entries_and_the_head_at_one_moment(
    dsn: str, conn: Conn, observer: Conn, check: Callable[[Conn], object], table: str
) -> None:
    heads = write_register(observer, "10A")
    conn.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.Identifier(table)))
    found = behind(
        dsn,
        observer,
        conn,
        check,
        meanwhile=lambda: heads.append(add_by_hand(conn, "10A", *marks(99))),
    )
    assert found in heads[-2:]


def test_the_memory_of_verify_does_not_grow_with_the_register(dsn: str, observer: Conn) -> None:
    entries = 30_000
    payload = json.dumps("x" * 2_500)
    write_register(observer, "small")
    last = GENESIS
    with (
        observer.transaction(),
        observer.cursor() as cursor,
        cursor.copy("COPY register_entries FROM STDIN") as copy,
    ):
        for seq in range(1, entries + 1):
            entry_hash = hash_by_hand("large", seq, last, payload)
            copy.write_row(("large", seq, payload, last, entry_hash))
            last = entry_hash
    observer.execute("INSERT INTO register_heads VALUES ('large', %s, %s)", (entries, last))
    script = """
import os
import psycopg
from training.day05.register import verify

def peak():
    with open("/proc/self/status") as status:
        return next(int(line.split()[1]) for line in status if line.startswith("VmHWM"))

with psycopg.connect(os.environ["REGISTER_DSN"]) as conn:
    verify(conn, "small")
    before = peak()
    print(verify(conn, "large").seq, peak() - before)
"""
    run = subprocess.run(
        [sys.executable, "-c", script],
        env=os.environ | {"REGISTER_DSN": dsn},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 0, run.stderr
    seq, kilobytes = map(int, run.stdout.split())
    assert seq == entries
    assert kilobytes < 50_000


@pytest.mark.demonstration
def test_a_complete_rewrite_is_not_found(conn: Conn, observer: Conn) -> None:
    original = write_register(observer, "10A")
    observer.execute("DELETE FROM register_entries WHERE seq > 2")
    observer.execute("UPDATE register_heads SET seq = 2, head_hash = %s", (original[1].entry_hash,))
    rewritten = write_register(observer, "10A", marks(99, 74, 85))
    assert rewritten[-1].seq == original[-1].seq
    assert rewritten[-1] != original[-1]
    assert verify(conn, "10A") == rewritten[-1]
    assert verify_all(conn) == {"10A": rewritten[-1]}


@pytest.mark.demonstration
def test_removing_the_last_entries_and_setting_the_head_back_is_not_found(
    conn: Conn, observer: Conn
) -> None:
    heads = write_register(observer, "10A")
    observer.execute("DELETE FROM register_entries WHERE seq > 3")
    observer.execute("UPDATE register_heads SET seq = 3, head_hash = %s", (heads[2].entry_hash,))
    assert verify(conn, "10A") == heads[2]
    assert verify_all(conn) == {"10A": heads[2]}


@pytest.mark.demonstration
def test_removing_a_class_with_its_head_is_not_found(conn: Conn, observer: Conn) -> None:
    write_register(observer, "10A")
    remaining = write_register(observer, "10B")[-1]
    observer.execute("DELETE FROM register_entries WHERE stream = '10A'")
    observer.execute("DELETE FROM register_heads WHERE stream = '10A'")
    with pytest.raises(UnknownStream):
        verify(conn, "10A")
    assert verify_all(conn) == {"10B": remaining}
    head = append(conn, "10A", PAYLOAD)
    assert head.seq == 1
    assert verify(conn, "10A") == head
