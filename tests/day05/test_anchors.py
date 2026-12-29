"""A5.3: tests of the anchors, written from their brief by someone who did not write the code."""

import base64
import dataclasses
import hashlib
import itertools
import json
import logging
import os
import pickle
import re
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import psycopg
import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from hypothesis import given, note, settings
from hypothesis import strategies as st
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus

from tests.day02.racing import release_together
from tests.day05.test_canonical import raw_texts
from tests.day05.test_register import (
    PAYLOAD,
    TOO_LONG_NAME,
    UNASSIGNED,
    WRITING_RIGHTS,
    ZOE,
    ZOE_IN_PARTS,
    assert_names_its_place,
    clear,
    head_row,
    interrupt,
    marks,
    rights,
    tables,
    write_register,
)
from training.day02.transactions import Conn
from training.day05 import anchors as anchors_module
from training.day05.anchors import (
    Anchor,
    AnchorRejected,
    AnchorRun,
    Checked,
    Signer,
    anchor_all,
    anchors_in,
    check_all,
    key_id_of,
    public_keys_from_environment,
    read_witness,
    signer_from_environment,
    write_witness,
)
from training.day05.register import ChainBroken, Head, UnknownStream, append, verify
from training.day05.schema import allow_anchoring, allow_writing, create_tables

type Keys = dict[str, Ed25519PublicKey]
type Found = dict[str, Checked | tuple[str, int]]

TIME_LIMIT = 30.0
PATIENCE = 5.0
TEN = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
AT = "2026-12-29T10:00:00Z"
ORDER_OF_THE_CURVE = 2**252 + 27742317777372353535851937790883648493
VARIABLES = ("ANCHOR_PRIVATE_KEY", "ANCHOR_PUBLIC_KEYS")

FIELDS = ["stream", "seq", "head_hash", "at", "key_id", "signature"]
ANCHORING_RIGHTS = {
    (table, column, "SELECT")
    for table, columns in {
        "register_entries": ["stream", "seq", "payload", "prev_hash", "entry_hash"],
        "register_heads": ["stream", "seq", "head_hash"],
        "register_anchors": ["anchor_id", *FIELDS],
    }.items()
    for column in columns
} | {("register_anchors", column, "INSERT") for column in FIELDS}

KEYS_THAT_ACCEPT_ANYTHING = [
    beginning + middle + end
    for beginning, middle, ends in [
        ("00", "00" * 30, ("00", "80")),
        ("01", "00" * 30, ("00", "80")),
        ("ec", "ff" * 30, ("7f", "ff")),
        ("ed", "ff" * 30, ("7f", "ff")),
        ("ee", "ff" * 30, ("7f", "ff")),
        ("26", "e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc", ("05", "85")),
        ("c7", "176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac03", ("7a", "fa")),
    ]
    for end in ends
]


@pytest.fixture(autouse=True)
def nothing_hangs() -> Iterator[None]:
    def give_up(*_: object) -> None:
        raise TimeoutError(f"the test was not done after {TIME_LIMIT} s")

    earlier = signal.signal(signal.SIGALRM, give_up)
    signal.setitimer(signal.ITIMER_REAL, TIME_LIMIT, PATIENCE)
    yield
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, earlier)


@pytest.fixture(autouse=True)
def no_keys_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in VARIABLES:
        monkeypatch.delenv(variable, raising=False)


@pytest.fixture
def key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


@pytest.fixture
def keys(key: Ed25519PrivateKey) -> Keys:
    return known_keys(key)


@pytest.fixture
def signer(key: Ed25519PrivateKey) -> Signer:
    return Signer(key)


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "witness"


@pytest.fixture
def anchorer(dsn: str, observer: Conn, role: str) -> Iterator[Conn]:
    allow_anchoring(observer, role)
    options = f"{conninfo_to_dict(dsn)['options']} -c role={role}"
    with psycopg.connect(dsn, options=options, autocommit=True) as conn:
        yield conn


def fingerprint(public_key: Ed25519PublicKey) -> str:
    return hashlib.sha256(public_key.public_bytes_raw()).hexdigest()[:16]


def known_keys(*private_keys: Ed25519PrivateKey) -> Keys:
    return {fingerprint(key.public_key()): key.public_key() for key in private_keys}


def signed_by_hand(stream: str, seq: int, head_hash: bytes, at: str) -> bytes:
    name = json.dumps(stream, ensure_ascii=False)
    written = f'{{"at":"{at}","head":"{head_hash.hex()}","seq":{seq},"stream":{name}}}'
    return b"anchor\0" + written.encode()


def sign(key: Ed25519PrivateKey, stream: str, head: Head, at: str = AT) -> Anchor:
    signature = key.sign(signed_by_hand(stream, head.seq, head.entry_hash, at))
    return Anchor(stream, head.seq, head.entry_hash, at, fingerprint(key.public_key()), signature)


def line(anchor: Anchor) -> bytes:
    name = json.dumps(anchor.stream, ensure_ascii=False)
    return (
        f'{{"at":"{anchor.at}","head":"{anchor.head_hash.hex()}","key":"{anchor.key_id}",'
        f'"seq":{anchor.seq},"signature":"{anchor.signature.hex()}","stream":{name}}}\n'
    ).encode()


def some_anchors(key: Ed25519PrivateKey, count: int, stream: str = "10A") -> list[Anchor]:
    return [
        sign(key, stream, Head(seq, hashlib.sha256(f"{stream} {seq}".encode()).digest()))
        for seq in range(1, count + 1)
    ]


def store(db: Conn, *anchors: Anchor) -> None:
    with db.cursor() as cursor:
        cursor.executemany(
            "INSERT INTO register_anchors (stream, seq, head_hash, at, key_id, signature)"
            " VALUES (%s, %s, %s, %s, %s, %s)",
            [[getattr(anchor, field) for field in FIELDS] for anchor in anchors],
        )


def stored(db: Conn) -> list[Anchor]:
    rows = db.execute(
        "SELECT stream, seq, head_hash, at, key_id, signature"
        " FROM register_anchors ORDER BY anchor_id"
    )
    return [Anchor(*row) for row in rows]


def cut_after(db: Conn, stream: str, head: Head | None) -> None:
    if head is None:
        db.execute("DELETE FROM register_entries WHERE stream = %s", (stream,))
        db.execute("DELETE FROM register_heads WHERE stream = %s", (stream,))
        return
    db.execute("DELETE FROM register_entries WHERE stream = %s AND seq > %s", (stream, head.seq))
    db.execute(
        "UPDATE register_heads SET seq = %s, head_hash = %s WHERE stream = %s",
        (head.seq, head.entry_hash, stream),
    )


def rewrite(db: Conn, stream: str, kept: Head | None, *values: int) -> list[Head]:
    cut_after(db, stream, kept)
    return write_register(db, stream, marks(*values))


def found(results: Mapping[str, Checked | ChainBroken]) -> Found:
    summary: Found = {}
    for stream, result in results.items():
        if isinstance(result, ChainBroken):
            assert_names_its_place(result, stream)
            kind = "anchor" if isinstance(result, AnchorRejected) else "entry"
            summary[stream] = (kind, result.seq)
        else:
            assert type(result) is Checked
            summary[stream] = result
    return summary


def in_background[T](call: Callable[[], T]) -> Future[T]:
    answer: Future[T] = Future()

    def run() -> None:
        try:
            answer.set_result(call())
        except BaseException as error:
            answer.set_exception(error)

    threading.Thread(target=run, daemon=True).start()
    return answer


@contextmanager
def another_process(script: str, *arguments: object) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [sys.executable, "-c", script, *map(str, arguments)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield process
    finally:
        process.kill()
        process.communicate()


def next_line(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    return process.stdout.readline().strip()


def finish(process: subprocess.Popen[str]) -> None:
    _, complaint = process.communicate("\n", timeout=TIME_LIMIT)
    assert process.returncode == 0, complaint


def wait_until_it_waits_for_the_file(path: Path, waiting: Future[Any]) -> None:
    inode = f":{path.stat().st_ino}"
    deadline = time.monotonic() + PATIENCE
    while time.monotonic() < deadline:
        if waiting.done():
            pytest.fail(f"the call did not wait for the other process: {waiting.result()!r}")
        locks = [entry.split() for entry in Path("/proc/locks").read_text().splitlines()]
        if any("->" in entry and any(part.endswith(inode) for part in entry) for entry in locks):
            return


@pytest.mark.parametrize(
    ("kept", "values", "seq"),
    [
        pytest.param(0, (99, 52, 63, 74, 85), 3, id="from the first entry"),
        pytest.param(2, (99, 74, 85), 3, id="from an anchored entry"),
        pytest.param(3, (99, 85), 5, id="between two anchors"),
        pytest.param(4, (99,), 5, id="the last entry"),
        pytest.param(4, (99, 1, 2), 5, id="the last entry and more after it"),
    ],
)
def test_a_complete_rewrite_is_found(
    conn: Conn,
    observer: Conn,
    key: Ed25519PrivateKey,
    keys: Keys,
    kept: int,
    values: tuple[int, ...],
    seq: int,
) -> None:
    heads = write_register(observer, "10A")
    untouched = write_register(observer, "10B")[-1]
    anchors = [sign(key, "10A", heads[2]), sign(key, "10A", heads[4]), sign(key, "10B", untouched)]
    rewritten = rewrite(observer, "10A", heads[kept - 1] if kept else None, *values)
    assert verify(conn, "10A") == rewritten[-1]
    assert found(check_all(conn, anchors, keys)) == {
        "10A": ("entry", seq),
        "10B": Checked(untouched, 5),
    }


@pytest.mark.parametrize("kept", [1, 3, 4])
def test_removing_the_last_entries_is_found(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys, kept: int
) -> None:
    heads = write_register(observer, "10A")
    anchors = [sign(key, "10A", heads[0]), sign(key, "10A", heads[4])]
    cut_after(observer, "10A", heads[kept - 1])
    assert verify(conn, "10A") == heads[kept - 1]
    assert found(check_all(conn, anchors, keys)) == {"10A": ("entry", kept + 1)}
    rewrite(observer, "10A", heads[kept - 1], *range(5 - kept))
    assert found(check_all(conn, anchors, keys)) == {"10A": ("entry", 5)}


def test_removing_a_class_with_its_head_is_found(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    remaining = write_register(observer, "10B")[-1]
    anchors = [sign(key, "10A", heads[2])]
    cut_after(observer, "10A", None)
    expected: Found = {"10A": ("entry", 1), "10B": Checked(remaining, 0)}
    assert found(check_all(conn, anchors, keys)) == expected
    append(observer, "10A", PAYLOAD)
    assert found(check_all(conn, anchors, keys)) == expected | {"10A": ("entry", 2)}
    rewrite(observer, "10A", None, 1, 2, 3, 4)
    assert found(check_all(conn, anchors, keys)) == expected | {"10A": ("entry", 3)}


def test_a_rewrite_with_all_anchors_signed_by_another_key_is_found(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    theirs = Ed25519PrivateKey.generate()
    write_register(observer, "10A")
    rewritten = rewrite(observer, "10A", None, 99, 52, 63, 74, 85)
    forged = [sign(theirs, "10A", rewritten[4]), sign(theirs, "10A", rewritten[2])]
    store(observer, *forged)
    assert found(check_all(conn, anchors_in(conn), known_keys(theirs))) == {
        "10A": Checked(rewritten[4], 5)
    }
    assert found(check_all(conn, anchors_in(conn), keys)) == {"10A": ("anchor", 3)}
    observer.execute("UPDATE register_anchors SET key_id = %s", (fingerprint(key.public_key()),))
    assert found(check_all(conn, anchors_in(conn), keys)) == {"10A": ("anchor", 3)}


def test_every_anchor_counts_not_only_the_newest(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    honest = sign(key, "10A", heads[2])
    rewritten = rewrite(observer, "10A", heads[1], 99, 74, 85, 96)
    careless = [
        sign(key, "10A", rewritten[1], "2026-12-29T11:00:00Z"),
        sign(key, "10A", rewritten[3], "2026-12-29T12:00:00Z"),
    ]
    assert found(check_all(conn, careless, keys)) == {"10A": Checked(rewritten[3], 6)}
    for order in itertools.permutations([honest, *careless]):
        assert found(check_all(conn, order, keys)) == {"10A": ("entry", 3)}

    clear(observer)
    heads = write_register(observer, "10A")
    cut_after(observer, "10A", heads[2])
    both = [sign(key, "10A", heads[4]), sign(key, "10A", heads[2], "2026-12-29T11:00:00Z")]
    for order in itertools.permutations(both):
        assert found(check_all(conn, order, keys)) == {"10A": ("entry", 4)}


def with_the_order_added(signature: bytes) -> bytes:
    number = int.from_bytes(signature[32:], "little") + ORDER_OF_THE_CURVE
    return signature[:32] + number.to_bytes(32, "little")


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda s: bytes([s[0] ^ 1]) + s[1:], id="first bit"),
        pytest.param(lambda s: s[:-1] + bytes([s[-1] ^ 1]), id="last byte"),
        pytest.param(lambda s: s[32:] + s[:32], id="halves swapped"),
        pytest.param(with_the_order_added, id="another number for the same signature"),
        pytest.param(lambda s: s[:-1], id="one byte short"),
        pytest.param(lambda s: s + b"\0", id="one byte more"),
        pytest.param(lambda s: b"", id="empty"),
        pytest.param(lambda s: bytes(64), id="zeros"),
        pytest.param(lambda s: b"\x01" + bytes(63), id="the signature nobody made"),
        pytest.param(lambda s: s.hex().encode(), id="as text"),
    ],
)
def test_an_anchor_with_a_bad_signature_is_rejected(
    conn: Conn,
    observer: Conn,
    key: Ed25519PrivateKey,
    keys: Keys,
    damage: Callable[[bytes], bytes],
) -> None:
    head = write_register(observer, "10A")[-1]
    good = sign(key, "10A", head)
    assert found(check_all(conn, [good], keys)) == {"10A": Checked(head, 5)}
    bad = dataclasses.replace(good, signature=damage(good.signature))
    assert found(check_all(conn, [bad], keys)) == {"10A": ("anchor", 5)}


def test_an_anchor_with_an_unknown_key_is_rejected(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    head = write_register(observer, "10A")[-1]
    healthy = write_register(observer, "10B")[-1]
    stranger, colleague = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    good = sign(key, "10A", head)
    both = known_keys(key, colleague)
    results = {
        name: found(check_all(conn, [sign(key, "10B", healthy), anchor], known))
        for name, anchor, known in [
            ("signed by a stranger", sign(stranger, "10A", head), both),
            ("names nobody", dataclasses.replace(good, key_id="0" * 16), both),
            ("names no key", dataclasses.replace(good, key_id=""), both),
            (
                "names a colleague",
                dataclasses.replace(good, key_id=fingerprint(colleague.public_key())),
                both,
            ),
            (
                "names it with a letter more",
                dataclasses.replace(good, key_id=good.key_id + "0"),
                both,
            ),
        ]
    }
    expected: Found = {"10A": ("anchor", 5), "10B": Checked(healthy, 5)}
    assert results == dict.fromkeys(results, expected)
    nobody = found(check_all(conn, [good], {}))
    assert nobody == {"10A": ("anchor", 5), "10B": Checked(healthy, 0)}
    assert found(check_all(conn, [sign(colleague, "10A", head), good], both)) == {
        "10A": Checked(head, 5),
        "10B": Checked(healthy, 0),
    }


def test_an_anchor_for_another_class_is_rejected(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    other = write_register(observer, "10B")[-1]
    old, new = sign(key, "10A", heads[1]), sign(key, "10A", heads[4])
    for name in ("10B", "10Z", "10a", "10A "):
        renamed = dataclasses.replace(new, stream=name)
        expected: Found = {
            "10A": Checked(heads[4], 2),
            "10B": Checked(other, 0),
            name: ("anchor", 5),
        }
        assert found(check_all(conn, [old, renamed], keys)) == expected
    swapped = [
        dataclasses.replace(new, stream="10B"),
        dataclasses.replace(sign(key, "10B", other), stream="10A"),
    ]
    assert found(check_all(conn, swapped, keys)) == {"10A": ("anchor", 5), "10B": ("anchor", 5)}


@pytest.mark.parametrize(
    ("change", "stream", "seq"),
    [
        ("stream = '10B'", "10B", 3),
        ("stream = '10Z'", "10Z", 3),
        ("stream = stream || ' '", "10A ", 3),
        ("stream = lower(stream)", "10a", 3),
        ("seq = 4", "10A", 4),
        ("seq = 2", "10A", 2),
        ("seq = seq + 1000", "10A", 1003),
        ("head_hash = sha256(head_hash)", "10A", 3),
        ("head_hash = set_byte(head_hash, 31, get_byte(head_hash, 31) # 1)", "10A", 3),
        ("head_hash = substring(head_hash FOR 31)", "10A", 3),
        ("at = '2026-12-29T10:00:01Z'", "10A", 3),
        ("at = '2026-12-29T10:00:00+00:00'", "10A", 3),
        ("at = '2026-12-29 10:00:00Z'", "10A", 3),
        ("at = '2025-12-29T10:00:00Z'", "10A", 3),
        ("key_id = upper(key_id) || ' '", "10A", 3),
        ("key_id = left(key_id, 15)", "10A", 3),
        ("signature = set_byte(signature, 0, get_byte(signature, 0) # 128)", "10A", 3),
        ("signature = signature || '\\x00'", "10A", 3),
    ],
)
def test_any_change_to_a_field_of_an_anchor_is_found(
    conn: Conn,
    observer: Conn,
    key: Ed25519PrivateKey,
    keys: Keys,
    change: str,
    stream: str,
    seq: int,
) -> None:
    heads = write_register(observer, "10A")
    other = write_register(observer, "10B")[-1]
    store(observer, *[sign(key, "10A", heads[n]) for n in (0, 2, 4)])
    healthy: Found = {"10A": Checked(heads[4], 5), "10B": Checked(other, 0)}
    assert found(check_all(conn, anchors_in(conn), keys)) == healthy
    observer.execute(
        sql.SQL("UPDATE register_anchors SET {} WHERE seq = 3").format(sql.SQL(change))
    )
    assert found(check_all(conn, anchors_in(conn), keys)) == healthy | {stream: ("anchor", seq)}


def changed_anchors(anchor: Anchor) -> st.SearchStrategy[Anchor]:
    def a_bit_changed(old: bytes) -> st.SearchStrategy[bytes]:
        def change(place: tuple[int, int]) -> bytes:
            return bytes(b ^ (1 << place[1]) if n == place[0] else b for n, b in enumerate(old))

        return st.tuples(st.integers(0, len(old) - 1), st.integers(0, 7)).map(change)

    seconds = st.integers(1, 10**9) | st.integers(-(10**9), -1)
    return st.one_of(
        raw_texts(first="\x01").map(lambda more: {"stream": f"{anchor.stream}-{more}"}),
        (st.integers(1, 2**64) | st.integers(-(2**64), -1)).map(
            lambda more: {"seq": anchor.seq + more}
        ),
        a_bit_changed(anchor.head_hash).map(lambda value: {"head_hash": value}),
        seconds.map(
            lambda more: {"at": f"{TEN + timedelta(seconds=more):%Y-%m-%dT%H:%M:%SZ}"},
        ),
        raw_texts(first="\x01").map(lambda more: {"at": f"{anchor.at}-{more}"}),
        raw_texts(first="\x01").map(lambda more: {"key_id": f"{anchor.key_id}-{more}"}),
        a_bit_changed(anchor.signature).map(lambda value: {"signature": value}),
    ).map(lambda change: dataclasses.replace(anchor, **change))


def test_a_random_change_to_a_random_field_of_an_anchor_is_found(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    first, second, third = (sign(key, "10A", heads[n]) for n in (0, 2, 4))

    @settings(deadline=None, max_examples=60)
    @given(changed_anchors(second))
    def check(changed: Anchor) -> None:
        note(f"{changed!r}")
        results = found(check_all(conn, [first, changed, third], keys))
        assert results[changed.stream] == ("anchor", changed.seq)

    check()


def test_a_bad_anchor_is_never_skipped(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    good = [sign(key, "10A", head) for head in heads]
    unsigned = [dataclasses.replace(anchor, signature=bytes(64)) for anchor in good]
    strange = [sign(Ed25519PrivateKey.generate(), "10A", head) for head in heads]
    for bad in (unsigned, strange):
        for place in range(5):
            given_anchors = [*good[:place], bad[place], *good[place:]]
            assert found(check_all(conn, given_anchors, keys)) == {"10A": ("anchor", place + 1)}
    several = [unsigned[3], *good, strange[1], unsigned[4], strange[2]]
    for order in (several, several[::-1]):
        assert found(check_all(conn, order, keys)) == {"10A": ("anchor", 2)}

    observer.execute("UPDATE register_entries SET payload = '0' WHERE seq = 1")
    assert found(check_all(conn, good, keys)) == {"10A": ("entry", 1)}
    assert found(check_all(conn, [*good, unsigned[4]], keys)) == {"10A": ("anchor", 5)}
    clear(observer)
    assert found(check_all(conn, [unsigned[4]], keys)) == {"10A": ("anchor", 5)}


def test_two_good_anchors_that_contradict_each_other_are_rejected(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    honest = [sign(key, "10A", head) for head in heads]
    others = [
        sign(key, "10A", Head(head.seq, hashlib.sha256(head.entry_hash).digest())) for head in heads
    ]
    again = sign(key, "10A", heads[1], "2026-12-29T11:00:00Z")
    assert found(check_all(conn, [*honest, again, *honest], keys)) == {"10A": Checked(heads[4], 5)}
    unsigned = [dataclasses.replace(anchor, signature=bytes(64)) for anchor in honest]
    for anchors, seq in [
        ([honest[2], others[2]], 3),
        ([*honest, others[3], others[1]], 2),
        ([honest[1], others[1], unsigned[3]], 2),
        ([honest[3], others[3], unsigned[1]], 2),
    ]:
        for order in (anchors, anchors[::-1]):
            assert found(check_all(conn, order, keys)) == {"10A": ("anchor", seq)}


@pytest.mark.parametrize(
    "odd",
    [
        pytest.param({"stream": ZOE_IN_PARTS}, id="name not in NFC"),
        pytest.param({"stream": UNASSIGNED}, id="name with an unassigned character"),
        pytest.param({"stream": ""}, id="empty name"),
        pytest.param({"stream": "10A\n10B, entry 1: %s {}"}, id="name that looks like a report"),
        pytest.param({"stream": TOO_LONG_NAME}, id="name too long for an index"),
        pytest.param({"seq": 0}, id="number 0"),
        pytest.param({"seq": -(2**63)}, id="smallest number"),
        pytest.param({"seq": 2**53}, id="number without a canonical form"),
        pytest.param({"seq": 2**63 - 1}, id="largest number"),
        pytest.param({"head_hash": b""}, id="no hash"),
        pytest.param({"head_hash": b"\xff" * 1_000_000}, id="long hash"),
        pytest.param({"at": ""}, id="no time"),
        pytest.param({"at": "x" * 1_000_000}, id="long time"),
        pytest.param({"at": ZOE_IN_PARTS}, id="time not in NFC"),
        pytest.param({"key_id": ""}, id="no key id"),
        pytest.param({"key_id": ZOE_IN_PARTS}, id="key id not in NFC"),
        pytest.param({"signature": b""}, id="no signature"),
        pytest.param({"signature": b"\xff" * 1_000_000}, id="long signature"),
    ],
)
def test_whatever_is_stored_as_an_anchor_is_rejected_and_stops_no_other_class(
    conn: Conn,
    observer: Conn,
    signer: Signer,
    key: Ed25519PrivateKey,
    keys: Keys,
    odd: dict[str, Any],
) -> None:
    heads = write_register(observer, "10A")
    other = write_register(observer, "10B")[-1]
    anchor = dataclasses.replace(sign(key, "10A", heads[2]), **odd)
    store(observer, anchor)
    healthy: Found = {"10A": Checked(heads[4], 0), "10B": Checked(other, 0)}
    rejected: Found = {anchor.stream: ("anchor", anchor.seq)}
    assert anchors_in(conn) == [anchor]
    assert found(check_all(conn, anchors_in(conn), keys)) == healthy | rejected
    run = anchor_all(conn, signer, keys)
    assert found(run.refused) == rejected
    assert {made.stream for made in run.made} == {"10A", "10B"} - {anchor.stream}
    assert anchor not in run.good


@pytest.mark.parametrize(
    "odd",
    [
        {"stream": "\ud800"},
        {"stream": "10\0"},
        {"at": "\ud800"},
        {"at": "\0"},
        {"key_id": "\ud800"},
        {"key_id": "\0"},
        {"seq": 2**70},
        {"seq": -(2**70)},
    ],
    ids=ascii,
)
def test_an_anchor_that_no_table_can_store_is_rejected_too(
    conn: Conn,
    observer: Conn,
    signer: Signer,
    key: Ed25519PrivateKey,
    keys: Keys,
    odd: dict[str, Any],
) -> None:
    heads = write_register(observer, "10A")
    anchor = dataclasses.replace(sign(key, "10A", heads[2]), **odd)
    rejected: Found = {anchor.stream: ("anchor", anchor.seq)}
    assert found(check_all(conn, [anchor], keys)) == {"10A": Checked(heads[4], 0)} | rejected
    assert found(anchor_all(conn, signer, keys, elsewhere=[anchor]).refused) == rejected


@pytest.mark.parametrize(
    ("stream", "seq", "head_hash", "at"),
    [
        pytest.param("10A", 0, bytes(32), AT, id="number 0"),
        pytest.param("10A", -1, bytes(32), AT, id="number -1"),
        pytest.param("10A", 2**53, bytes(32), AT, id="number without a canonical form"),
        pytest.param("10A", 3, b"", AT, id="no hash"),
        pytest.param("10A", 3, bytes(31), AT, id="hash of 31 bytes"),
        pytest.param("10A", 3, bytes(33), AT, id="hash of 33 bytes"),
        pytest.param(ZOE_IN_PARTS, 3, bytes(32), AT, id="name not in NFC"),
        pytest.param(UNASSIGNED, 3, bytes(32), AT, id="name with an unassigned character"),
        pytest.param("10A", 3, bytes(32), ZOE_IN_PARTS, id="time not in NFC"),
    ],
)
def test_a_right_signature_does_not_excuse_an_impossible_anchor(
    conn: Conn,
    key: Ed25519PrivateKey,
    keys: Keys,
    stream: str,
    seq: int,
    head_hash: bytes,
    at: str,
) -> None:
    anchor = sign(key, stream, Head(seq, head_hash), at)
    assert found(check_all(conn, [anchor], keys)) == {stream: ("anchor", seq)}


@pytest.mark.parametrize(
    "name", ["10A", "10\0", TOO_LONG_NAME, "", " "], ids=lambda n: ascii(n[:5])
)
def test_a_good_anchor_about_a_class_without_entries_is_broken_at_entry_1(
    conn: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys, name: str
) -> None:
    anchor = sign(key, name, Head(3, bytes(32)))
    assert found(check_all(conn, [anchor], keys)) == {name: ("entry", 1)}
    assert found(anchor_all(conn, signer, keys, elsewhere=[anchor]).refused) == {name: ("entry", 1)}


def test_the_signed_bytes_of_a_known_anchor(key: Ed25519PrivateKey) -> None:
    signer = Signer(key)
    known = [
        (
            signer.sign("10A", Head(20, b"\xab" * 32), TEN),
            b'anchor\x00{"at":"2026-12-29T10:00:00Z","head":"'
            + b"ab" * 32
            + b'","seq":20,"stream":"10A"}',
        ),
        (
            signer.sign(
                'Zo\u00eb "\n', Head(2**53 - 1, bytes(32)), datetime(2027, 1, 2, tzinfo=UTC)
            ),
            b'anchor\x00{"at":"2027-01-02T00:00:00Z","head":"'
            + b"00" * 32
            + b'","seq":9007199254740991,"stream":"Zo\xc3\xab \\"\\n"}',
        ),
    ]
    for anchor, signed in known:
        key.public_key().verify(anchor.signature, signed)
        assert anchor.signature == key.sign(signed)
        assert type(anchor) is Anchor
    first = known[0][0]
    assert (first.stream, first.seq, first.head_hash) == ("10A", 20, b"\xab" * 32)
    assert (first.at, first.key_id) == (AT, fingerprint(key.public_key()))


def test_the_key_id_is_the_fingerprint_of_the_public_key(key: Ed25519PrivateKey) -> None:
    published = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    assert key_id_of(Ed25519PublicKey.from_public_bytes(published)) == "21fe31dfa154a261"
    signer = Signer(key)
    assert signer.public_key.public_bytes_raw() == key.public_key().public_bytes_raw()
    assert signer.key_id == key_id_of(key.public_key()) == fingerprint(key.public_key())
    assert signer.sign("10A", Head(1, bytes(32)), TEN).key_id == signer.key_id


def test_the_job_anchors_every_class_with_new_entries(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    names = ["new", "up to date", "grown", "anchored elsewhere", "anchored out of order", ZOE]
    heads = {name: write_register(observer, name) for name in names}
    earlier = [
        sign(key, "up to date", heads["up to date"][4]),
        sign(key, "grown", heads["grown"][2]),
        sign(key, "anchored out of order", heads["anchored out of order"][4]),
        sign(
            key, "anchored out of order", heads["anchored out of order"][2], "2026-12-29T11:00:00Z"
        ),
    ]
    store(observer, *earlier)
    elsewhere = [sign(key, "anchored elsewhere", heads["anchored elsewhere"][4])]
    before = datetime.now(UTC).replace(microsecond=0)
    run = anchor_all(conn, signer, keys, elsewhere=iter(elsewhere))
    after = datetime.now(UTC)
    assert type(run) is AnchorRun
    assert run.refused == {}
    assert sorted(made.stream for made in run.made) == sorted(["new", "grown", ZOE])
    for made in run.made:
        assert Head(made.seq, made.head_hash) == heads[made.stream][4]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", made.at)
        assert before <= datetime.fromisoformat(made.at) <= after
        assert made == sign(key, made.stream, heads[made.stream][4], made.at)
    for anchors in (stored(observer), anchors_in(conn)):
        assert Counter(anchors) == Counter([*earlier, *run.made])
    everything = [*anchors_in(conn), *elsewhere]
    assert found(check_all(conn, everything, keys)) == {
        name: Checked(heads[name][4], 5) for name in names
    }

    assert anchor_all(conn, signer, keys, elsewhere=elsewhere).made == []
    head = append(observer, "up to date", PAYLOAD)
    again = anchor_all(conn, signer, keys, clock=lambda: TEN, elsewhere=elsewhere)
    assert again.made == [sign(key, "up to date", head)]


def test_an_empty_register_has_nothing_to_check_and_nothing_to_anchor(
    conn: Conn, signer: Signer, keys: Keys
) -> None:
    assert anchors_in(conn) == []
    assert check_all(conn, [], keys) == {}
    assert anchor_all(conn, signer, keys) == AnchorRun([], [], {})


def test_the_job_does_not_sign_a_class_that_does_not_pass(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    names = ["10A", "10B", "10C", "10D", "10E", "10F", "10G", "10H"]
    heads = {name: write_register(observer, name) for name in names}
    anchors = [
        sign(key, "10C", heads["10C"][2]),
        sign(key, "10F", heads["10F"][2]),
        dataclasses.replace(sign(key, "10E", heads["10E"][1]), signature=bytes(64)),
        sign(key, "10H", heads["10H"][3]),
    ]
    store(observer, *anchors)
    observer.execute("UPDATE register_entries SET payload = '0' WHERE stream = '10A' AND seq = 2")
    observer.execute("UPDATE register_heads SET head_hash = '' WHERE stream = '10C'")
    rewrite(observer, "10F", None, 99, 52, 63, 74, 85)
    cut_after(observer, "10H", None)
    run = anchor_all(conn, signer, keys, clock=lambda: TEN)
    assert found(run.refused) == {
        "10A": ("entry", 2),
        "10C": ("entry", 5),
        "10E": ("anchor", 2),
        "10F": ("entry", 3),
        "10H": ("entry", 1),
    }
    healthy = {sign(key, name, heads[name][4]) for name in ("10B", "10D", "10G")}
    assert set(run.made) == healthy
    assert len(run.made) == 3
    assert Counter(stored(observer)) == Counter([*anchors, *run.made])


def after_statement(conn: Conn, number: int, action: Callable[[], object]) -> Callable[[], bool]:
    seen = itertools.count(1)
    acted: list[int] = []

    def act() -> None:
        if next(seen) == number:
            acted.append(number)
            action()

    interrupt(conn, act)
    return lambda: bool(acted)


def test_the_job_signs_the_head_it_recomputed_whatever_happens_to_the_stored_one(
    conn: Conn, observer: Conn, signer: Signer, keys: Keys
) -> None:
    outcomes = set()
    for number in range(1, 200):
        clear(observer)
        observer.execute("DELETE FROM register_anchors")
        head = write_register(observer, "10A")[-1]
        acted = after_statement(
            conn,
            number,
            lambda: observer.execute("UPDATE register_heads SET head_hash = sha256('forged')"),
        )
        run = anchor_all(conn, signer, keys)
        assert [Head(made.seq, made.head_hash) for made in run.made] in ([], [head])
        assert bool(run.made) != bool(run.refused)
        outcomes.add(bool(run.made))
        if not acted():
            break
    assert outcomes == {True, False}


def test_an_anchor_covers_only_what_existed_at_the_time_it_names(
    dsn: str, conn: Conn, observer: Conn, signer: Signer, keys: Keys
) -> None:
    names = ("10A", "10B", "10C")
    for name in names:
        write_register(observer, name)
    existing: dict[str, dict[str, int]] = {}
    with psycopg.connect(dsn) as other:

        def clock() -> datetime:
            now = TEN + timedelta(seconds=len(existing))
            existing[f"{now:%Y-%m-%dT%H:%M:%SZ}"] = {
                name: head_row(observer, name).seq for name in names
            }
            for name in names:
                append(other, name, PAYLOAD)
            return now

        run = anchor_all(conn, signer, keys, clock=clock)
    assert sorted(made.stream for made in run.made) == list(names)
    for made in run.made:
        assert made.seq <= existing[made.at][made.stream]


def test_the_job_never_contradicts_an_anchor_it_was_given(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    names = ["rewritten", "shortened", "removed", "disputed"]
    heads = {name: write_register(observer, name) for name in names}
    healthy = write_register(observer, "healthy")[-1]
    honest = [sign(key, name, heads[name][4]) for name in names]
    rewritten = rewrite(observer, "rewritten", heads["rewritten"][3], 99)[-1]
    cut_after(observer, "shortened", heads["shortened"][2])
    cut_after(observer, "removed", None)
    disputed = sign(key, "disputed", Head(5, rewritten.entry_hash))
    expected: Found = {
        "rewritten": ("entry", 5),
        "shortened": ("entry", 4),
        "removed": ("entry", 1),
        "disputed": ("anchor", 5),
    }
    run = anchor_all(conn, signer, keys, clock=lambda: TEN, elsewhere=[*honest, disputed])
    assert found(run.refused) == expected
    assert run.made == stored(observer) == [sign(key, "healthy", healthy)]

    store(observer, *honest)
    run = anchor_all(conn, signer, keys, elsewhere=(anchor for anchor in [disputed]))
    assert found(run.refused) == expected
    assert run.made == []


def test_the_job_refuses_a_key_that_nobody_knows(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    head = write_register(observer, "10A")[-1]
    before = tables(observer)
    stranger = Signer(Ed25519PrivateKey.generate())
    for known in (keys, {}):
        with pytest.raises(ValueError):
            anchor_all(conn, stranger, known)
    assert stored(observer) == []
    assert tables(observer) == before
    colleague = Ed25519PrivateKey.generate()
    run = anchor_all(conn, Signer(colleague), known_keys(key, colleague), clock=lambda: TEN)
    assert run.made == [sign(colleague, "10A", head)]


def test_the_next_run_makes_up_for_one_that_died_before_the_witness(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys, path: Path
) -> None:
    first = anchor_all(conn, signer, keys)
    write_witness(path, first.good)
    assert not path.exists()
    heads = {name: write_register(observer, name)[-1] for name in ("10A", "10B", "10C")}
    observer.execute("ALTER TABLE register_anchors ADD CONSTRAINT is_full CHECK (anchor_id < 3)")
    with pytest.raises(errors.CheckViolation):
        anchor_all(conn, signer, keys, clock=lambda: TEN)
    observer.execute("ALTER TABLE register_anchors DROP CONSTRAINT is_full")
    assert len(stored(observer)) == 2

    run = anchor_all(conn, signer, keys, clock=lambda: TEN)
    assert len(run.made) == 1
    late = anchor_all(conn, signer, keys)
    assert late.made == []
    everything = {sign(key, name, head) for name, head in heads.items()}
    for good in (run.good, late.good):
        assert Counter(good) == Counter(everything)
    write_witness(path, late.good)
    assert Counter(read_witness(path)) == Counter(everything)


def test_good_has_every_good_anchor_of_the_classes_that_passed_once(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    names = ("grown", "up to date", "changed", "with a bad anchor", "new")
    heads = {name: write_register(observer, name) for name in names}
    old = {name: sign(key, name, heads[name][1]) for name in names if name != "new"}
    newest = sign(key, "up to date", heads["up to date"][4])
    only_elsewhere = sign(key, "grown", heads["grown"][3])
    bad = dataclasses.replace(
        sign(key, "with a bad anchor", heads["with a bad anchor"][3]), signature=bytes(64)
    )
    observer.execute(
        "UPDATE register_entries SET payload = '0' WHERE stream = 'changed' AND seq = 5"
    )
    store(observer, *old.values(), newest, newest, bad)
    elsewhere = [old["grown"], only_elsewhere, only_elsewhere, newest, old["changed"]]
    run = anchor_all(conn, signer, keys, clock=lambda: TEN, elsewhere=iter(elsewhere))
    made = [sign(key, name, heads[name][4]) for name in ("grown", "new")]
    assert Counter(run.made) == Counter(made)
    assert Counter(run.good) == Counter(
        [old["grown"], only_elsewhere, old["up to date"], newest, *made]
    )
    assert found(run.refused) == {"changed": ("entry", 5), "with a bad anchor": ("anchor", 4)}
    assert only_elsewhere not in stored(observer)


def test_a_good_result_says_how_much_is_anchored(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    anchors = [sign(key, "10A", head) for head in heads]
    for some, anchored in [
        ([], 0),
        (anchors[:1], 1),
        ([anchors[1], anchors[3]], 4),
        ([anchors[3], anchors[1]], 4),
        ([*anchors, *anchors], 5),
    ]:
        assert check_all(conn, some, keys) == {"10A": Checked(heads[4], anchored)}
        assert check_all(conn, iter(some), keys) == {"10A": Checked(heads[4], anchored)}


@pytest.mark.demonstration
def test_changes_after_the_newest_anchor_are_not_found(
    conn: Conn, observer: Conn, key: Ed25519PrivateKey, keys: Keys
) -> None:
    heads = write_register(observer, "10A")
    anchors = [sign(key, "10A", heads[2])]
    rewritten = rewrite(observer, "10A", heads[2], 98, 99)
    assert found(check_all(conn, anchors, keys)) == {"10A": Checked(rewritten[-1], 3)}
    cut_after(observer, "10A", heads[2])
    assert found(check_all(conn, anchors, keys)) == {"10A": Checked(heads[2], 3)}


def test_a_deleted_anchor_is_remembered_by_the_witness(
    conn: Conn, observer: Conn, signer: Signer, keys: Keys, path: Path
) -> None:
    heads = write_register(observer, "10A")
    write_witness(path, anchor_all(conn, signer, keys).good)
    observer.execute("DELETE FROM register_anchors")
    assert found(check_all(conn, [*anchors_in(conn), *read_witness(path)], keys)) == {
        "10A": Checked(heads[4], 5)
    }
    cut_after(observer, "10A", heads[2])
    both = [*anchors_in(conn), *read_witness(path)]
    assert found(check_all(conn, both, keys)) == {"10A": ("entry", 4)}
    run = anchor_all(conn, signer, keys, elsewhere=read_witness(path))
    assert found(run.refused) == {"10A": ("entry", 4)}
    assert run.made == run.good == stored(observer) == []


@pytest.mark.demonstration
def test_without_a_witness_a_deleted_anchor_is_not_missed(
    conn: Conn, observer: Conn, signer: Signer, keys: Keys
) -> None:
    write_register(observer, "10A")
    remembered = anchor_all(conn, signer, keys).made
    observer.execute("DELETE FROM register_anchors")
    rewritten = rewrite(observer, "10A", None, 99, 52, 63)[-1]
    assert found(check_all(conn, anchors_in(conn), keys)) == {"10A": Checked(rewritten, 0)}
    assert len(anchor_all(conn, signer, keys).made) == 1
    assert found(check_all(conn, anchors_in(conn), keys)) == {"10A": Checked(rewritten, 3)}
    assert found(check_all(conn, [*anchors_in(conn), *remembered], keys)) == {"10A": ("entry", 4)}


def test_the_witness_never_changes_a_line_it_has(key: Ed25519PrivateKey, path: Path) -> None:
    anchors = some_anchors(key, 5)
    write_witness(path, anchors[:1])
    assert path.read_bytes() == line(anchors[0])
    write_witness(path, (anchor for anchor in [anchors[2]]))
    written = line(anchors[0]) + line(anchors[2])
    assert path.read_bytes() == written
    for nothing_new in ([], anchors[:1], [anchors[2], anchors[0], anchors[2]]):
        write_witness(path, nothing_new)
        assert path.read_bytes() == written
    write_witness(path, [*anchors, *anchors])
    content = path.read_bytes()
    assert content.startswith(written)
    assert Counter(content.splitlines(keepends=True)) == Counter(map(line, anchors))
    assert read_witness(path)[:2] == [anchors[0], anchors[2]]
    later = sign(key, "10A", Head(1, anchors[0].head_hash), "2026-12-29T11:00:00Z")
    write_witness(path, [anchors[0], later])
    assert path.read_bytes() == content + line(later)


def test_the_witness_gives_back_every_anchor_that_the_register_can_have(
    key: Ed25519PrivateKey, path: Path
) -> None:
    names = [ZOE, "10\u2028A", "10\u0085A", '10"\\\n\r\t\x0b\x1c\x7f', "10\0", "\U0001f600", " "]
    anchors = [sign(key, name, Head(2**53 - 1, b"\xab" * 32)) for name in names]
    path.write_bytes(b"")
    for anchor in anchors:
        write_witness(path, [anchor])
    assert read_witness(path) == anchors
    path.write_bytes(line(anchors[0]) + line(anchors[1]) + line(anchors[2]))
    assert read_witness(path) == anchors[:3]


def test_the_witness_is_made_only_when_there_is_something_to_write(
    key: Ed25519PrivateKey, path: Path
) -> None:
    write_witness(path, [])
    write_witness(path, iter([]))
    assert not path.exists()
    path.touch()
    write_witness(path, [])
    assert path.read_bytes() == b""
    anchors = some_anchors(key, 1)
    write_witness(path, anchors)
    assert read_witness(path) == anchors


@pytest.mark.parametrize(
    "odd",
    [
        {"stream": ZOE_IN_PARTS},
        {"stream": UNASSIGNED},
        {"stream": "\ud800"},
        {"seq": 2**53},
        {"head_hash": b""},
        {"head_hash": bytes(31)},
        {"signature": bytes(63)},
        {"signature": bytes(65)},
        {"at": ZOE_IN_PARTS},
        {"key_id": "\ud800"},
    ],
    ids=ascii,
)
def test_an_anchor_that_cannot_be_written_stops_all_of_them(
    key: Ed25519PrivateKey, path: Path, odd: dict[str, Any]
) -> None:
    anchors = some_anchors(key, 3)
    anchors[1] = dataclasses.replace(anchors[1], **odd)
    with pytest.raises(ValueError):
        write_witness(path, anchors)
    assert not path.exists()
    path.write_bytes(line(anchors[0]))
    with pytest.raises(ValueError):
        write_witness(path, anchors)
    assert path.read_bytes() == line(anchors[0])


@pytest.mark.parametrize(
    "odd",
    [{"seq": 0}, {"seq": -1}, {"key_id": "x"}, {"key_id": ""}, {"at": "yesterday"}, {"stream": ""}],
    ids=ascii,
)
def test_what_the_witness_accepts_it_can_read(
    key: Ed25519PrivateKey, path: Path, odd: dict[str, Any]
) -> None:
    anchor = dataclasses.replace(some_anchors(key, 1)[0], **odd)
    try:
        write_witness(path, [anchor])
    except ValueError:
        assert not path.exists()
    else:
        assert read_witness(path) == [anchor]


def test_the_witness_is_on_the_disk_before_the_writer_returns(
    key: Ed25519PrivateKey, path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[object] = []

    def recording(real: Callable[[int], None]) -> Callable[[Any], None]:
        def sync(file: Any) -> None:
            descriptor = file if isinstance(file, int) else file.fileno()
            real(descriptor)
            status = os.fstat(descriptor)
            if stat.S_ISDIR(status.st_mode):
                synced.append(status.st_ino)
            else:
                synced.append(Path(f"/proc/self/fd/{descriptor}").read_bytes())

        return sync

    for name in ("fsync", "fdatasync"):
        sync = recording(getattr(os, name))
        monkeypatch.setattr(os, name, sync)
        monkeypatch.setattr(anchors_module, name, sync, raising=False)
    anchors = some_anchors(key, 2)
    for some in (anchors[:1], anchors, anchors, []):
        is_new = not path.exists()
        synced.clear()
        write_witness(path, some)
        assert path.read_bytes() in synced
        assert not is_new or path.parent.stat().st_ino in synced


WRITER_THAT_WAITS_BEFORE_THE_DISK = """
import os
import sys
from pathlib import Path

real_sync = os.fsync

def sync_when_told(descriptor):
    print("syncing", flush=True)
    sys.stdin.readline()
    real_sync(descriptor)

os.fsync = os.fdatasync = sync_when_told

from training.day05.anchors import read_witness, write_witness

write_witness(Path(sys.argv[1]), read_witness(Path(sys.argv[2])))
"""

WRITER_IN_A_RACE = """
import sys
from pathlib import Path

from training.day05.anchors import read_witness, write_witness

anchors = read_witness(Path(sys.argv[2]))
print("ready", flush=True)
sys.stdin.readline()
for start in range(0, len(anchors), 4):
    write_witness(Path(sys.argv[1]), anchors[start : start + 8])
"""

READER_THAT_SHARES = """
import fcntl
import sys

with open(sys.argv[1], "rb") as file:
    fcntl.flock(file, fcntl.LOCK_SH)
    fcntl.lockf(file, fcntl.LOCK_SH)
    print("reading", flush=True)
    sys.stdin.readline()
"""


def test_two_at_once_write_every_anchor_once(
    key: Ed25519PrivateKey, path: Path, tmp_path: Path
) -> None:
    first, second, third = some_anchors(key, 3)
    path.write_bytes(line(first))
    source = tmp_path / "source"
    source.write_bytes(line(second))
    with another_process(WRITER_THAT_WAITS_BEFORE_THE_DISK, path, source) as writer:
        assert next_line(writer) == "syncing"
        waiting = in_background(lambda: write_witness(path, [second, third]))
        wait_until_it_waits_for_the_file(path, waiting)
        finish(writer)
        waiting.result(timeout=TIME_LIMIT)
    assert path.read_bytes() == line(first) + line(second) + line(third)

    anchors = some_anchors(key, 60, "10B")
    source.write_bytes(b"".join(map(line, anchors)))
    path.unlink()
    with (
        another_process(WRITER_IN_A_RACE, path, source) as one,
        another_process(WRITER_IN_A_RACE, path, source) as two,
        another_process(WRITER_IN_A_RACE, path, source) as three,
    ):
        writers = (one, two, three)
        assert [next_line(writer) for writer in writers] == ["ready"] * 3
        for writer in writers:
            assert writer.stdin is not None
            writer.stdin.write("\n")
            writer.stdin.flush()
        for writer in writers:
            finish(writer)
    assert Counter(path.read_bytes().splitlines(keepends=True)) == Counter(map(line, anchors))
    assert Counter(read_witness(path)) == Counter(anchors)


def test_a_reader_waits_for_a_writer_and_a_writer_for_a_reader(
    key: Ed25519PrivateKey, path: Path, tmp_path: Path
) -> None:
    first, second, third = some_anchors(key, 3)
    path.write_bytes(line(first))
    source = tmp_path / "source"
    source.write_bytes(line(second))
    with another_process(WRITER_THAT_WAITS_BEFORE_THE_DISK, path, source) as writer:
        assert next_line(writer) == "syncing"
        reading = in_background(lambda: read_witness(path))
        wait_until_it_waits_for_the_file(path, reading)
        finish(writer)
        assert reading.result(timeout=TIME_LIMIT) == [first, second]
    with another_process(READER_THAT_SHARES, path) as reader:
        assert next_line(reader) == "reading"
        reading = in_background(lambda: read_witness(path))
        assert reading.result(timeout=PATIENCE) == [first, second]
        writing = in_background(lambda: write_witness(path, [third]))
        wait_until_it_waits_for_the_file(path, writing)
        assert path.read_bytes() == line(first) + line(second)
        finish(reader)
        writing.result(timeout=TIME_LIMIT)
    assert read_witness(path) == [first, second, third]


def replaced(old: bytes, new: bytes) -> Callable[[bytes], bytes]:
    def damage(good: bytes) -> bytes:
        damaged = good.replace(old, new, 1)
        assert damaged != good
        return damaged

    return damage


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda good: good[:-1], id="no newline at the end"),
        pytest.param(lambda good: good[:-20], id="cut off"),
        pytest.param(lambda good: good + good[:1], id="one byte of another line"),
        pytest.param(lambda good: good[:60] + b"\n" + good, id="cut off and gone on"),
        pytest.param(lambda good: good[:60] + good, id="glued together"),
        pytest.param(lambda good: good + b"\n", id="an empty line"),
        pytest.param(lambda good: b"\n", id="nothing but a newline"),
        pytest.param(lambda good: b" \n" + good, id="a blank line"),
        pytest.param(lambda good: good[:-1] + b"\r\n", id="a carriage return"),
        pytest.param(lambda good: good[:-1] + b" \n", id="a space at the end"),
        pytest.param(lambda good: b" " + good, id="a space at the beginning"),
        pytest.param(replaced(b'"seq":', b'"seq": '), id="a space inside"),
        pytest.param(replaced(b'"head":"ab', b'"head":"ab '), id="a space in the hash"),
        pytest.param(replaced(b'"seq":20,', b""), id="a member missing"),
        pytest.param(replaced(b'"seq":20', b'"note":1,"seq":20'), id="a member more"),
        pytest.param(replaced(b'"head"', b'"hash"'), id="a member with another name"),
        pytest.param(replaced(b'"seq":20', b'"seq":20,"seq":20'), id="a member twice"),
        pytest.param(replaced(b'"seq":20', b'"seq":19,"seq":20'), id="a member twice, not equal"),
        pytest.param(
            lambda good: b'{"stream":"class-7b",' + good[1:].replace(b',"stream":"class-7b"', b""),
            id="another order",
        ),
        pytest.param(replaced(b'"head":"ab', b'"head":"AB'), id="upper case in the hash"),
        pytest.param(replaced(b'"signature":"cd', b'"signature":"CD'), id="upper case signature"),
        pytest.param(replaced(b'"key":"ef', b'"key":"EF'), id="upper case in the key id"),
        pytest.param(replaced(b'"head":"ab', b'"head":"'), id="a hash too short"),
        pytest.param(replaced(b'"head":"ab', b'"head":"abab'), id="a hash too long"),
        pytest.param(replaced(b'"head":"ab', b'"head":"xy'), id="a hash of other letters"),
        pytest.param(replaced(b'"signature":"cd', b'"signature":"'), id="a signature too short"),
        pytest.param(replaced(b'"seq":20', b'"seq":"20"'), id="a number as text"),
        pytest.param(replaced(b'"seq":20', b'"seq":20.0'), id="a fraction"),
        pytest.param(replaced(b'"seq":20', b'"seq":2e1'), id="an exponent"),
        pytest.param(replaced(b'"seq":20', b'"seq":020'), id="a zero in front"),
        pytest.param(replaced(b'"seq":20', b'"seq":true'), id="true"),
        pytest.param(replaced(b'"seq":20', b'"seq":null'), id="null"),
        pytest.param(replaced(b'"seq":20', b'"seq":NaN'), id="NaN"),
        pytest.param(replaced(b"20,", b"9007199254740992,"), id="a number too large"),
        pytest.param(replaced(b"20,", b"9" * 5000 + b","), id="a number of 5000 digits"),
        pytest.param(replaced(b'"class-7b"', b'["class-7b"]'), id="a name in a list"),
        pytest.param(replaced(b'"class-7b"', b"7"), id="a number as name"),
        pytest.param(replaced(b"class", b"cl\\u0061ss"), id="a letter escaped"),
        pytest.param(replaced(b"class", b"Zoe\xcc\x88"), id="a name not in NFC"),
        pytest.param(replaced(b"class", b"\\ud800"), id="half a character"),
        pytest.param(replaced(b"class", b"\xff"), id="not UTF-8"),
        pytest.param(replaced(b"class", b"\0"), id="a zero byte"),
        pytest.param(lambda good: b"\xef\xbb\xbf" + good, id="a byte order mark"),
        pytest.param(lambda good: b"[" + good[:-1] + b"]\n", id="a list"),
        pytest.param(lambda good: b"{}\n", id="an empty object"),
        pytest.param(lambda good: b"[]\n", id="an empty list"),
        pytest.param(lambda good: b"null\n", id="nothing"),
        pytest.param(lambda good: b"[" * 100_000 + b"\n", id="100,000 levels"),
        pytest.param(lambda good: b"hello\n", id="not JSON"),
        pytest.param(lambda good: bytes(4096), id="zeros"),
    ],
)
def test_a_damaged_or_missing_witness_is_an_error(
    key: Ed25519PrivateKey, path: Path, damage: Callable[[bytes], bytes]
) -> None:
    good = Anchor("class-7b", 20, b"\xab" * 32, AT, "ef" * 8, b"\xcd" * 64)
    another = some_anchors(key, 1)
    with pytest.raises(FileNotFoundError):
        read_witness(path)
    assert not path.exists()
    path.touch()
    with pytest.raises(ValueError):
        read_witness(path)
    path.write_bytes(line(good) + line(another[0]))
    assert read_witness(path) == [good, *another]

    damaged = damage(line(good))
    for content in (damaged, line(another[0]) + damaged):
        path.write_bytes(content)
        with pytest.raises(ValueError):
            read_witness(path)
        for more in ([], another, some_anchors(key, 2, "10B")):
            with pytest.raises(ValueError):
                write_witness(path, more)
        assert path.read_bytes() == content


CHANGES_TO_THE_ANCHORS = [
    "UPDATE register_anchors SET seq = 1",
    "UPDATE register_anchors SET signature = signature",
    "DELETE FROM register_anchors",
    "TRUNCATE register_anchors",
    "MERGE INTO register_anchors a USING register_heads h ON a.stream = h.stream"
    " WHEN MATCHED THEN DELETE",
    "INSERT INTO register_anchors (stream, seq, head_hash, at, key_id, signature)"
    " SELECT stream, seq, head_hash, '', '', '' FROM register_heads"
    " ON CONFLICT (anchor_id) DO UPDATE SET seq = 1",
    "INSERT INTO register_anchors OVERRIDING SYSTEM VALUE"
    " SELECT 99, stream, seq, head_hash, '', '', '' FROM register_heads",
    "ALTER TABLE register_anchors DROP COLUMN signature",
    "ALTER TABLE register_anchors DISABLE TRIGGER ALL",
    "DROP TABLE register_anchors",
]


def test_the_writing_role_cannot_touch_the_anchors(
    writer: Conn, observer: Conn, role: str, key: Ed25519PrivateKey
) -> None:
    store(observer, sign(key, "10A", write_register(observer, "10A")[-1]))
    everything = (tables(observer), stored(observer))
    assert rights(observer, role) == WRITING_RIGHTS
    observer.execute(
        sql.SQL("GRANT ALL ON register_anchors TO {} WITH GRANT OPTION").format(
            sql.Identifier(role)
        )
    )
    assert rights(observer, role) > WRITING_RIGHTS
    allow_writing(observer, role)
    assert rights(observer, role) == WRITING_RIGHTS
    for statement in [
        "SELECT * FROM register_anchors",
        "SELECT count(*) FROM register_anchors",
        "SELECT stream FROM register_anchors",
        "INSERT INTO register_anchors (stream, seq, head_hash, at, key_id, signature)"
        " VALUES ('10A', 1, '', '', '', '')",
        *CHANGES_TO_THE_ANCHORS,
    ]:
        with pytest.raises(errors.InsufficientPrivilege):
            writer.execute(sql.SQL(statement))
    with pytest.raises(errors.InsufficientPrivilege):
        anchors_in(writer)
    assert (tables(observer), stored(observer)) == everything
    assert append(writer, "10A", PAYLOAD).seq == 6


def test_the_anchoring_role_can_only_read_and_add_anchors(
    anchorer: Conn, observer: Conn, role: str, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    head = write_register(observer, "10A")[-1]
    assert rights(observer, role) == ANCHORING_RIGHTS
    run = anchor_all(anchorer, signer, keys, clock=lambda: TEN)
    assert run.made == stored(observer) == anchors_in(anchorer) == [sign(key, "10A", head)]
    assert found(check_all(anchorer, anchors_in(anchorer), keys)) == {"10A": Checked(head, 5)}
    everything = (tables(observer), stored(observer))
    for statement in [
        *CHANGES_TO_THE_ANCHORS,
        "INSERT INTO register_entries SELECT '10B', seq, payload, prev_hash, entry_hash"
        " FROM register_entries",
        "UPDATE register_entries SET payload = '99'",
        "DELETE FROM register_entries",
        "TRUNCATE register_entries",
        "INSERT INTO register_heads VALUES ('10B', 0, '')",
        "UPDATE register_heads SET seq = 1",
        "DELETE FROM register_heads",
        "TRUNCATE register_heads",
        "SELECT nextval(pg_get_serial_sequence('register_anchors', 'anchor_id'))",
        "SELECT setval(pg_get_serial_sequence('register_anchors', 'anchor_id'), 1)",
    ]:
        with pytest.raises(errors.InsufficientPrivilege):
            anchorer.execute(sql.SQL(statement))
    with pytest.raises(errors.InsufficientPrivilege):
        append(anchorer, "10A", PAYLOAD)
    assert (tables(observer), stored(observer)) == everything


def test_the_last_call_decides_the_rights_of_a_role(conn: Conn, observer: Conn, role: str) -> None:
    observer.execute(
        sql.SQL(
            "GRANT ALL ON register_entries, register_heads, register_anchors TO {}"
            " WITH GRANT OPTION"
        ).format(sql.Identifier(role))
    )
    before = rights(observer, role)
    allow_anchoring(conn, role)
    conn.rollback()
    assert rights(observer, role) == before
    for allow, expected in [
        (allow_anchoring, ANCHORING_RIGHTS),
        (allow_anchoring, ANCHORING_RIGHTS),
        (allow_writing, WRITING_RIGHTS),
        (allow_anchoring, ANCHORING_RIGHTS),
    ]:
        allow(conn, role)
        conn.commit()
        assert rights(observer, role) == expected


def test_the_table_of_the_anchors_is_added_to_a_register_that_exists(
    conn: Conn, observer: Conn
) -> None:
    write_register(observer, "10A")
    before = tables(observer)
    observer.execute("DROP TABLE register_anchors")
    for _ in range(2):
        create_tables(conn)
    conn.commit()
    assert tables(observer) == before
    columns = observer.execute(
        "SELECT column_name::text, data_type::text, is_nullable::text, identity_generation::text"
        " FROM information_schema.columns"
        " WHERE table_schema = current_schema() AND table_name = 'register_anchors'"
        " ORDER BY ordinal_position"
    ).fetchall()
    assert columns == [
        ("anchor_id", "bigint", "NO", "ALWAYS"),
        ("stream", "text", "NO", None),
        ("seq", "bigint", "NO", None),
        ("head_hash", "bytea", "NO", None),
        ("at", "text", "NO", None),
        ("key_id", "text", "NO", None),
        ("signature", "bytea", "NO", None),
    ]


def test_temporary_tables_change_nothing_for_the_anchors(
    anchorer: Conn,
    observer: Conn,
    role: str,
    signer: Signer,
    key: Ed25519PrivateKey,
    keys: Keys,
) -> None:
    heads = write_register(observer, "10A")
    old = sign(key, "10A", heads[2])
    store(observer, old)
    for table in ("register_heads", "register_entries", "register_anchors"):
        anchorer.execute(
            sql.SQL("CREATE TEMPORARY TABLE {table} (LIKE {table} INCLUDING ALL)").format(
                table=sql.Identifier(table)
            )
        )
    forged = write_register(anchorer, "10A", marks(1, 2, 3))
    store(anchorer, sign(key, "10A", forged[2]))
    in_the_way = (tables(anchorer), stored(anchorer))
    assert anchors_in(anchorer) == [old]
    assert found(check_all(anchorer, [old], keys)) == {"10A": Checked(heads[4], 3)}
    run = anchor_all(anchorer, signer, keys, clock=lambda: TEN)
    assert run.made == [sign(key, "10A", heads[4])]
    assert stored(observer) == [old, *run.made]
    assert (tables(anchorer), stored(anchorer)) == in_the_way

    observer.execute("CREATE TEMPORARY TABLE register_anchors (LIKE register_anchors)")
    allow_writing(observer, role)
    assert not {right for right in rights(observer, role) if right[0] == "register_anchors"}
    allow_anchoring(observer, role)
    observer.execute("DROP TABLE pg_temp.register_anchors")
    assert rights(observer, role) == ANCHORING_RIGHTS


@pytest.mark.parametrize("state", [TransactionStatus.INTRANS, TransactionStatus.INERROR])
@pytest.mark.parametrize("name", ["anchors_in", "check_all", "anchor_all"])
def test_an_open_transaction_is_refused_and_none_is_left_open(
    conn: Conn,
    observer: Conn,
    signer: Signer,
    key: Ed25519PrivateKey,
    keys: Keys,
    name: str,
    state: TransactionStatus,
) -> None:
    anchor = sign(key, "10A", write_register(observer, "10A")[2])
    calls: dict[str, Callable[[], object]] = {
        "anchors_in": lambda: anchors_in(conn),
        "check_all": lambda: check_all(conn, [anchor], keys),
        "anchor_all": lambda: anchor_all(conn, signer, keys, elsewhere=[anchor]),
    }
    if state is TransactionStatus.INTRANS:
        conn.execute("SELECT 1")
    else:
        with pytest.raises(errors.DivisionByZero):
            conn.execute("SELECT 1 / 0")
    with pytest.raises(RuntimeError):
        calls[name]()
    assert conn.info.transaction_status is state
    assert stored(observer) == []
    conn.rollback()
    calls[name]()
    assert conn.info.transaction_status is TransactionStatus.IDLE
    append(observer, "10A", PAYLOAD)
    with pytest.raises(ValueError):
        anchor_all(conn, signer, keys, clock=lambda: datetime(2026, 12, 29))
    assert conn.info.transaction_status is TransactionStatus.IDLE


def everything_stored(db: Conn) -> str:
    names = db.execute(
        "SELECT c.relname FROM pg_class c WHERE c.relkind = 'r'"
        " AND c.relnamespace = current_schema()::regnamespace"
    ).fetchall()
    rows = [
        row[0]
        for (name,) in names
        for row in db.execute(sql.SQL("SELECT t::text FROM {} t").format(sql.Identifier(name)))
    ]
    return "\n".join(rows)


def test_the_private_key_comes_only_from_the_environment(
    conn: Conn, observer: Conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    secret = first.private_bytes_raw()
    public = first.public_key().public_bytes_raw()
    (tmp_path / ".env").write_text(
        f"ANCHOR_PRIVATE_KEY={secret.hex()}\nANCHOR_PUBLIC_KEYS={public.hex()}\n"
    )
    monkeypatch.chdir(tmp_path)
    for from_environment in (signer_from_environment, public_keys_from_environment):
        with pytest.raises(ValueError):
            from_environment()

    for private_key in (first, second):
        monkeypatch.setenv("ANCHOR_PRIVATE_KEY", private_key.private_bytes_raw().hex())
        assert signer_from_environment().key_id == fingerprint(private_key.public_key())
    monkeypatch.delenv("ANCHOR_PRIVATE_KEY")
    with pytest.raises(ValueError):
        signer_from_environment()

    monkeypatch.setenv("ANCHOR_PRIVATE_KEY", secret.hex().upper())
    monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", public.hex())
    write_register(observer, "10A")
    run = anchor_all(conn, signer_from_environment(), public_keys_from_environment())
    dump = everything_stored(observer)
    assert run.made[0].key_id in dump
    assert run.made[0].signature.hex() in dump
    as_text = secret.hex()
    assert not [
        form
        for form in (as_text, as_text.encode().hex(), as_text.upper().encode().hex())
        if form in dump.lower()
    ]
    assert base64.b64encode(secret).decode().rstrip("=") not in dump


def leaks(error: BaseException, secret: bytes) -> list[str]:
    digits = secret.hex()
    fragments = [digits[start : start + 12] for start in (0, 26, 52)]
    places = []

    def look(place: str, value: object) -> None:
        shown = repr(value).lower() + str(value).lower()
        squeezed = shown.replace(" ", "")
        raw = isinstance(value, bytes | bytearray) and secret in value
        if raw or repr(secret)[2:-1].lower() in shown or any(f in squeezed for f in fragments):
            places.append(place)

    pending: list[BaseException | None] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        look(f"{type(current).__name__}", current)
        look("its arguments", current.args)
        look("the traceback", "".join(traceback.format_exception(current)))
        for frame, _ in traceback.walk_tb(current.__traceback__):
            if str(frame.f_globals.get("__name__")).startswith("training."):
                for name, value in frame.f_locals.items():
                    look(f"{name} in {frame.f_code.co_name}", value)
        pending += [current.__cause__, current.__context__]
    return places


def malformed(good: str) -> dict[str, str]:
    return {
        "empty": "",
        "a digit short": good[:-1],
        "a digit more": good + "0",
        "a letter more": good + "g",
        "another letter": good[:-1] + "g",
        "a space in front": " " + good,
        "a space behind": good + " ",
        "a newline behind": good + "\n",
        "a space instead of a digit": good[:-1] + " ",
        "a newline instead of a digit": good[:-1] + "\n",
        "in pairs": " ".join(good[start : start + 2] for start in range(0, 64, 2)),
        "with a prefix": "0x" + good,
        "a prefix instead of digits": "0x" + good[2:],
        "an underscore instead of a digit": good[:30] + "_" + good[31:],
        "a digit of another script": good[:-1] + "\uff11",
        "quoted": f'"{good}"',
        "half of it": good[:32],
        "twice": good + good,
    }


def test_the_private_key_appears_in_no_error_and_no_repr(
    conn: Conn,
    observer: Conn,
    key: Ed25519PrivateKey,
    keys: Keys,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    secret = key.private_bytes_raw()
    for name, value in malformed(secret.hex()).items():
        for written in (value, value.upper()):
            monkeypatch.setenv("ANCHOR_PRIVATE_KEY", written)
            with pytest.raises(ValueError) as caught:
                signer_from_environment()
            assert "ANCHOR_PRIVATE_KEY" in str(caught.value)
            assert leaks(caught.value, secret) == [], name

    monkeypatch.setenv("ANCHOR_PRIVATE_KEY", secret.hex())
    signer = signer_from_environment()
    write_register(observer, "10A")
    forbidden = [secret.hex(), repr(secret)[2:-1], signer.public_key.public_bytes_raw().hex()]
    for shown in (repr(signer), str(signer), f"{signer}", repr([signer]), ascii(signer)):
        assert signer.key_id in shown
        assert not [text for text in forbidden if text in shown]
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        for thing in (signer, [signer]):
            with pytest.raises(TypeError) as refused:
                pickle.dumps(thing, protocol)
            assert leaks(refused.value, secret) == []

    mistakes: list[Callable[[], object]] = [
        lambda: signer.sign("10A", Head(1, bytes(32)), datetime(2026, 12, 29)),
        lambda: signer.sign("10A", Head(0, bytes(32)), TEN),
        lambda: signer.sign(ZOE_IN_PARTS, Head(1, bytes(32)), TEN),
        lambda: anchor_all(conn, signer, {}),
        lambda: anchor_all(conn, signer, keys, clock=lambda: datetime(2026, 12, 29)),
    ]
    for mistake in mistakes:
        with pytest.raises((ValueError, TypeError)) as wrong:
            mistake()
        assert leaks(wrong.value, secret) == []
    with caplog.at_level(logging.DEBUG):
        run = anchor_all(conn, signer, keys)
    assert len(run.made) == 1
    said = "".join([repr(run), caplog.text, *capfd.readouterr()])
    assert secret.hex() not in said.lower()


def test_a_missing_or_malformed_key_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    one, two = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    private = one.private_bytes_raw().hex()
    first, second = (key.public_key().public_bytes_raw().hex() for key in (one, two))
    lists = {
        "a comma behind": f"{first},",
        "a comma in front": f",{first}",
        "two commas": f"{first},,{second}",
        "only a comma": ",",
        "a space after the comma": f"{first}, {second}",
        "a space before the comma": f"{first} ,{second}",
        "a newline after the comma": f"{first},\n{second}",
        "a semicolon": f"{first};{second}",
        "a space between": f"{first} {second}",
        "a newline between": f"{first}\n{second}",
        "the second one short": f"{first},{second[:-1]}",
        "the first one short": f"{first[:-1]},{second}",
    }
    for variable, from_environment, content in [
        ("ANCHOR_PRIVATE_KEY", signer_from_environment, private),
        ("ANCHOR_PUBLIC_KEYS", public_keys_from_environment, first),
    ]:
        with pytest.raises(ValueError, match=variable):
            from_environment()
        for name, value in malformed(content).items():
            monkeypatch.setenv(variable, value)
            with pytest.raises(ValueError, match=variable) as caught:
                from_environment()
            assert content[:12] not in str(caught.value).lower(), name
        monkeypatch.delenv(variable)
    for name, value in lists.items():
        monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", value)
        with pytest.raises(ValueError, match="ANCHOR_PUBLIC_KEYS") as caught:
            public_keys_from_environment()
        assert first[:12] not in str(caught.value), name

    for written, expected in [
        (first, [one]),
        (first.upper(), [one]),
        (f"{first},{second}", [one, two]),
        (f"{first},{first}", [one]),
        (f"{first},{second.upper()},{first.upper()}", [one, two]),
    ]:
        monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", written)
        known = public_keys_from_environment()
        assert {key_id: key.public_bytes_raw() for key_id, key in known.items()} == {
            fingerprint(key.public_key()): key.public_key().public_bytes_raw() for key in expected
        }
    for written in (private, private.upper()):
        monkeypatch.setenv("ANCHOR_PRIVATE_KEY", written)
        signer = signer_from_environment()
        assert type(signer) is Signer
        assert signer.public_key.public_bytes_raw().hex() == first


def accepts_a_signature_that_nobody_made(public_key: Ed25519PublicKey) -> bool:
    for n in range(200):
        message = signed_by_hand("10A", n, bytes(32), AT)
        try:
            public_key.verify(b"\x01" + bytes(63), message)
        except InvalidSignature:
            continue
        return True
    return False


@pytest.mark.parametrize("weak", KEYS_THAT_ACCEPT_ANYTHING)
def test_a_public_key_that_accepts_anything_is_refused(
    monkeypatch: pytest.MonkeyPatch, weak: str
) -> None:
    assert accepts_a_signature_that_nobody_made(
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(weak))
    )
    good = [Ed25519PrivateKey.generate().public_key().public_bytes_raw().hex() for _ in range(5)]
    for written in (weak, weak.upper(), ",".join([*good, weak]), ",".join([weak, *good])):
        monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", written)
        with pytest.raises(ValueError, match="ANCHOR_PUBLIC_KEYS") as caught:
            public_keys_from_environment()
        assert weak not in str(caught.value).lower()
    monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", ",".join(good))
    assert len(public_keys_from_environment()) == 5


class NoZoneAfterAll(tzinfo):
    def utcoffset(self, moment: datetime | None) -> None:
        return None

    dst = utcoffset

    def tzname(self, moment: datetime | None) -> str:
        return "nowhere"


def stopped_at(moment: datetime) -> Callable[[], datetime]:
    return lambda: moment


def test_a_time_without_a_zone_is_refused(
    conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    head = write_register(observer, "10A")[-1]
    without = [datetime(2026, 12, 29, 10), datetime(2026, 12, 29, 10, tzinfo=NoZoneAfterAll())]
    for moment in without:
        with pytest.raises(ValueError):
            signer.sign("10A", head, moment)
        with pytest.raises(ValueError):
            anchor_all(conn, signer, keys, clock=stopped_at(moment))
    assert stored(observer) == []

    india, newfoundland = (
        timezone(timedelta(hours=5, minutes=30)),
        timezone(-timedelta(hours=3, minutes=30)),
    )
    for moment, text in [
        (datetime(2026, 12, 29, 10, 0, 0, 999_999, tzinfo=UTC), AT),
        (datetime(2026, 12, 29, 15, 30, tzinfo=india), AT),
        (datetime(2026, 12, 31, 23, 45, 59, 1, tzinfo=newfoundland), "2027-01-01T03:15:59Z"),
    ]:
        assert signer.sign("10A", head, moment) == sign(key, "10A", head, text)


@pytest.mark.parametrize(
    "head", [Head(0, bytes(32)), Head(-1, bytes(32)), Head(1, b""), Head(1, bytes(31))], ids=repr
)
def test_a_head_that_no_entry_can_have_is_refused(signer: Signer, head: Head) -> None:
    with pytest.raises(ValueError):
        signer.sign("10A", head, TEN)


def test_no_false_alarm_while_others_append_and_anchor(
    dsn: str, conn: Conn, signer: Signer, keys: Keys, path: Path
) -> None:
    def append_often(conn: Conn, name: str) -> list[ChainBroken]:
        for mark in range(12):
            append(conn, name, {"mark": mark})
        return []

    def anchor_often(conn: Conn) -> list[ChainBroken]:
        return [
            alarm for _ in range(10) for alarm in anchor_all(conn, signer, keys).refused.values()
        ]

    def anchor_with_the_witness(conn: Conn) -> list[ChainBroken]:
        alarms: list[ChainBroken] = []
        for _ in range(10):
            elsewhere: Iterable[Anchor] = read_witness(path) if path.exists() else ()
            run = anchor_all(conn, signer, keys, elsewhere=elsewhere)
            write_witness(path, run.good)
            alarms += run.refused.values()
        return alarms

    def check_often(conn: Conn) -> list[ChainBroken]:
        return [
            result
            for _ in range(15)
            for result in check_all(conn, anchors_in(conn), keys).values()
            if isinstance(result, ChainBroken)
        ]

    workers: list[Callable[[Conn], list[ChainBroken]]] = [
        *[lambda conn: append_often(conn, "10A")] * 2,
        *[lambda conn: append_often(conn, "10B")] * 2,
        anchor_often,
        anchor_with_the_witness,
        check_often,
        check_often,
    ]
    alarms = release_together(dsn, len(workers), lambda conn, n: workers[n](conn))
    assert alarms == [[]] * len(workers)
    write_witness(path, anchor_all(conn, signer, keys).good)
    for anchors in (anchors_in(conn), read_witness(path)):
        assert found(check_all(conn, anchors, keys)) == {
            name: Checked(verify(conn, name), 24) for name in ("10A", "10B")
        }


def test_what_happens_between_two_statements_raises_no_alarm(
    dsn: str, conn: Conn, observer: Conn, signer: Signer, key: Ed25519PrivateKey, keys: Keys
) -> None:
    write_register(observer, "10A")
    names = itertools.cycle(["10A", "10B"])
    with psycopg.connect(dsn) as other:
        other.execute("SET lock_timeout = '3s'")
        other.commit()

        def meanwhile() -> None:
            name = next(names)
            store(observer, sign(key, name, append(other, name, PAYLOAD)))

        interrupt(conn, meanwhile)
        for _ in range(3):
            results = found(check_all(conn, anchors_in(conn), keys))
            assert [name for name, result in results.items() if type(result) is tuple] == []
            assert anchor_all(conn, signer, keys).refused == {}
    assert found(check_all(observer, anchors_in(observer), keys)) == {
        name: Checked(head_row(observer, name), head_row(observer, name).seq)
        for name in ("10A", "10B")
    }


def test_verify_with_known_heads(conn: Conn, observer: Conn) -> None:
    heads = write_register(observer, "10A")
    right = {head.seq: head.entry_hash for head in heads}
    wrong = {seq: hashlib.sha256(entry_hash).digest() for seq, entry_hash in right.items()}

    def broken_at(known: Mapping[int, bytes], stream: str = "10A") -> int:
        with pytest.raises(ChainBroken) as caught:
            verify(conn, stream, known=known)
        assert_names_its_place(caught.value, stream)
        assert conn.info.transaction_status is TransactionStatus.IDLE
        return int(caught.value.seq)

    for known in ({}, right, {1: right[1]}, {5: right[5]}, {4: right[4], 2: right[2]}):
        assert verify(conn, "10A", known=known) == heads[-1]
    assert [broken_at(right | {seq: wrong[seq]}) for seq in right] == [1, 2, 3, 4, 5]
    assert broken_at({5: wrong[5], 2: wrong[2]}) == 2
    assert broken_at({3: b""}) == 3
    assert broken_at({3: right[4]}) == 3
    assert [broken_at({seq: right[1]}) for seq in (6, 7, 2**63, 2**70)] == [6, 6, 6, 6]
    assert broken_at({7: right[1], 4: wrong[4]}) == 4

    for impossible in (0, -1):
        for stream in ("10A", "10Z"):
            with pytest.raises(ValueError):
                verify(conn, stream, known={impossible: bytes(32)})
    for stream in ("10Z", "10\0", "\ud800", TOO_LONG_NAME, ""):
        assert broken_at({3: right[3]}, stream) == 1
        with pytest.raises(UnknownStream):
            verify(conn, stream, known={})

    observer.execute("UPDATE register_heads SET seq = 3, head_hash = %s", (right[3],))
    assert broken_at(right) == 4
    assert broken_at({7: right[1]}) == 6
    assert broken_at({5: wrong[5]}) == 5
    observer.execute("DELETE FROM register_heads")
    assert broken_at(right) == 1
    assert broken_at({5: wrong[5]}) == 5
    observer.execute("UPDATE register_entries SET payload = '0' WHERE seq = 3")
    assert broken_at({4: wrong[4]}) == 3
    observer.execute("DELETE FROM register_entries")
    assert broken_at(right) == 1
