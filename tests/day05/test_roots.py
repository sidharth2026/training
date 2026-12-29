"""A5.5: tests of the proofs, and of one signature over many streams."""

import dataclasses
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from hypothesis import given
from hypothesis import strategies as st

from training.day02.transactions import Conn
from training.day05.anchors import Anchor, AnchorRejected, Signer, check_all
from training.day05.merkle import (
    inclusion_proof,
    leaf_hash,
    merkle_root,
    node_hash,
    root_from_proof,
)
from training.day05.register import ChainBroken, Head, append, hash_entry, verify
from training.day05.roots import (
    Receipt,
    ReceiptRejected,
    RootRun,
    anchor_together,
    problem_with,
    sign_together,
    verify_with_receipts,
)

type Keys = dict[str, Ed25519PublicKey]

TEN = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
CLASSES = ["class-7a", "class-7b", "class 8 é", "class-9", "class-10"]
LEAVES = [b"leaf %d" % number for number in range(40)]
SIZES = range(1, len(LEAVES) + 1)

PUBLISHED_LEAVES = [
    bytes.fromhex(text)
    for text in (
        "",
        "00",
        "10",
        "2021",
        "3031",
        "40414243",
        "5051525354555657",
        "606162636465666768696a6b6c6d6e6f",
    )
]
PUBLISHED_ROOTS = [
    "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d",
    "fac54203e7cc696cf0dfcb42c92a1d9dbaf70ad9e621f4bd8d98662f00e3c125",
    "aeb6bcfe274b70a14fb067a5e5578264db0fa9b51af5e0ba159158f329e06e77",
    "d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b7",
    "4e3bbb1f7b478dcfe71fb631631519a3bca12c9aefca1612bfce4c13a86264d4",
    "76e67dadbcdf1e10e1b74ddc608abd2f98dfb16fbce75277b5232a127f2087ef",
    "ddb89be403809e325750d3d263cd78929c2942b7942a34b77e122c9594a74c8c",
    "5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328",
]


@pytest.fixture
def signer() -> Signer:
    return Signer(Ed25519PrivateKey.generate())


@pytest.fixture
def keys(signer: Signer) -> Keys:
    return {signer.key_id: signer.public_key}


@pytest.fixture
def school(observer: Conn) -> Conn:
    for name in CLASSES:
        for number in range(1, 5):
            append(observer, name, {"student": f"s{number}", "marks": 40 + number})
    return observer


def anchored(conn: Conn, signer: Signer, *earlier: Receipt) -> RootRun:
    keys = {signer.key_id: signer.public_key}
    return anchor_together(conn, signer, keys, earlier, clock=lambda: TEN)


def rewrite(conn: Conn, stream: str, seq: int, marks: int) -> None:
    rows = conn.execute(
        "SELECT seq, payload FROM register_entries WHERE stream = %s ORDER BY seq", (stream,)
    ).fetchall()
    previous = bytes(32)
    for number, payload in rows:
        if number == seq:
            payload["marks"] = marks
        entry_hash = hash_entry(stream, number, previous, payload)
        conn.execute(
            "UPDATE register_entries SET payload = %s, prev_hash = %s, entry_hash = %s"
            " WHERE stream = %s AND seq = %s",
            (json.dumps(payload), previous, entry_hash, stream, number),
        )
        previous = entry_hash
    conn.execute("UPDATE register_heads SET head_hash = %s WHERE stream = %s", (previous, stream))


def remove(conn: Conn, condition: str, stream: str) -> None:
    for table in ("register_entries", "register_heads"):
        conn.execute(f"DELETE FROM {table} WHERE stream {condition} %s".encode(), (stream,))


def other(value: bytes) -> bytes:
    return bytes([value[0] ^ 1]) + value[1:]


@pytest.mark.parametrize("size", range(1, 9))
def test_the_roots_are_those_that_others_publish_for_rfc_6962(size: int) -> None:
    assert merkle_root(PUBLISHED_LEAVES[:size]).hex() == PUBLISHED_ROOTS[size - 1]


@pytest.mark.parametrize("size", SIZES)
def test_every_proof_rebuilds_the_root(size: int) -> None:
    leaves = LEAVES[:size]
    for index, leaf in enumerate(leaves):
        proof = inclusion_proof(leaves, index)
        assert root_from_proof(leaf, index, size, proof) == merkle_root(leaves)


@pytest.mark.parametrize("size", SIZES)
def test_a_different_leaf_does_not(size: int) -> None:
    leaves = LEAVES[:size]
    for index in range(size):
        proof = inclusion_proof(leaves, index)
        for wrong in {*leaves, b"", b"leaf 40"} - {leaves[index]}:
            assert root_from_proof(wrong, index, size, proof) != merkle_root(leaves)


@pytest.mark.parametrize("size", SIZES)
def test_a_proof_that_is_too_long_or_too_short_is_refused(size: int) -> None:
    leaves = LEAVES[:size]
    for index, leaf in enumerate(leaves):
        proof = inclusion_proof(leaves, index)
        wrong = [[*proof, bytes(32)], [bytes(32), *proof], [*proof, *proof, bytes(32)]]
        if proof:
            wrong += [proof[1:], proof[:-1], []]
        for one in wrong:
            with pytest.raises(ValueError, match="hashes, not"):
                root_from_proof(leaf, index, size, one)


@pytest.mark.parametrize("size", SIZES)
def test_a_proof_fits_one_place_only_in_a_tree_of_its_size(size: int) -> None:
    leaves = LEAVES[:size]
    root = merkle_root(leaves)
    for index, leaf in enumerate(leaves):
        proof = inclusion_proof(leaves, index)
        for place in set(range(size)) - {index}:
            try:
                assert root_from_proof(leaf, place, size, proof) != root
            except ValueError:
                continue


def test_a_proof_can_fit_a_tree_of_another_size() -> None:
    proof = inclusion_proof(LEAVES[:3], 2)
    root = merkle_root(LEAVES[:3])
    assert root_from_proof(LEAVES[2], 2, 3, proof) == root
    assert root_from_proof(LEAVES[2], 1, 2, proof) == root


@given(st.data())
def test_a_proof_with_anything_changed_does_not_lead_to_the_root(data: st.DataObject) -> None:
    size = data.draw(st.integers(3, 40))
    index = data.draw(st.integers(0, size - 2))
    leaves = LEAVES[:size]
    proof = inclusion_proof(leaves, index)
    first, second = data.draw(st.permutations(range(len(proof))).map(lambda order: order[:2]))
    changed, swapped = list(proof), list(proof)
    changed[first] = other(changed[first])
    swapped[first], swapped[second] = swapped[second], swapped[first]
    for wrong in (changed, swapped):
        assert root_from_proof(leaves[index], index, size, wrong) != merkle_root(leaves)


@pytest.mark.parametrize(("index", "size"), [(-1, 3), (3, 3), (4, 3), (0, 0), (0, -1)])
def test_a_place_outside_the_tree_is_refused(index: int, size: int) -> None:
    with pytest.raises(IndexError):
        root_from_proof(LEAVES[0], index, size, [])


@pytest.mark.parametrize("length", [0, 31, 33, 64])
def test_a_hash_of_another_length_is_refused(length: int) -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        root_from_proof(LEAVES[0], 0, 2, [bytes(length)])


def test_an_inner_node_does_not_pass_as_a_leaf() -> None:
    a, b, c, d = map(leaf_hash, LEAVES[:4])
    assert node_hash(node_hash(a, b), node_hash(c, d)) == merkle_root(LEAVES[:4])
    assert root_from_proof(a + b, 0, 2, [node_hash(c, d)]) != merkle_root(LEAVES[:4])


def test_one_signature_covers_every_stream(school: Conn, signer: Signer, keys: Keys) -> None:
    run = anchored(school, signer)
    assert sorted(run.receipts) == sorted(CLASSES)
    assert run.refused == {}
    assert len({receipt.signed for receipt in run.receipts.values()}) == 1
    for name, receipt in run.receipts.items():
        assert problem_with(receipt, keys) is None
        assert receipt.head == verify(school, name)
        assert receipt.signed.size == len(CLASSES)
        assert receipt.signed.at == "2026-12-29T10:00:00Z"


@pytest.mark.parametrize("name", CLASSES)
def test_one_stream_is_verified_with_only_its_own_entries_and_its_proof(
    school: Conn, signer: Signer, keys: Keys, name: str
) -> None:
    receipt = anchored(school, signer).receipts[name]
    append(school, name, {"student": "s5", "marks": 45})
    remove(school, "<>", name)
    checked = verify_with_receipts(school, name, [receipt], keys)
    assert (checked.head.seq, checked.anchored) == (5, 4)


@pytest.mark.parametrize("seq", [1, 3, 4])
def test_a_rewritten_stream_is_found_and_not_signed_again(
    school: Conn, signer: Signer, keys: Keys, seq: int
) -> None:
    first = anchored(school, signer)
    rewrite(school, "class-7b", seq, 99)
    assert verify(school, "class-7b").seq == 4
    with pytest.raises(ChainBroken) as caught:
        verify_with_receipts(school, "class-7b", [first.receipts["class-7b"]], keys)
    assert (caught.value.stream, caught.value.seq) == ("class-7b", 4)
    second = anchored(school, signer, *first.receipts.values())
    assert list(second.refused) == ["class-7b"]
    assert sorted(second.receipts) == sorted(set(CLASSES) - {"class-7b"})
    assert all(problem_with(receipt, keys) is None for receipt in second.receipts.values())


def test_a_stream_that_was_cut_off_or_removed_is_found(school: Conn, signer: Signer) -> None:
    first = anchored(school, signer)
    remove(school, "=", "class-9")
    school.execute("DELETE FROM register_entries WHERE stream = 'class-10' AND seq > 2")
    school.execute(
        "UPDATE register_heads SET (seq, head_hash) = (SELECT seq, entry_hash"
        " FROM register_entries WHERE stream = 'class-10' AND seq = 2) WHERE stream = 'class-10'"
    )
    second = anchored(school, signer, *first.receipts.values())
    assert {name: broken.seq for name, broken in second.refused.items()} == {
        "class-9": 1,
        "class-10": 3,
    }


def change(receipt: Receipt, **changes: Any) -> Receipt:
    return dataclasses.replace(receipt, **changes)


def change_root(receipt: Receipt, **changes: Any) -> Receipt:
    return change(receipt, signed=dataclasses.replace(receipt.signed, **changes))


CHANGES: dict[str, Callable[[Receipt], Receipt]] = {
    "stream": lambda one: change(one, stream="class-7c"),
    "stream without form": lambda one: change(one, stream="e\u0301"),
    "number": lambda one: change(one, head=Head(3, one.head.entry_hash)),
    "number 0": lambda one: change(one, head=Head(0, one.head.entry_hash)),
    "head": lambda one: change(one, head=Head(4, other(one.head.entry_hash))),
    "salt": lambda one: change(one, salt=other(one.salt)),
    "index": lambda one: change(one, index=one.index ^ 1),
    "index outside": lambda one: change(one, index=5),
    "proof": lambda one: change(one, proof=(other(one.proof[0]), *one.proof[1:])),
    "proof too short": lambda one: change(one, proof=one.proof[1:]),
    "proof too long": lambda one: change(one, proof=(*one.proof, bytes(32))),
    "size": lambda one: change_root(one, size=6),
    "root": lambda one: change_root(one, root=other(one.signed.root)),
    "time": lambda one: change_root(one, at="2026-12-29T10:00:01Z"),
    "key id": lambda one: change_root(one, key_id="0" * 16),
    "signature": lambda one: change_root(one, signature=other(one.signed.signature)),
    "no signature": lambda one: change_root(one, signature=b""),
}


@pytest.mark.parametrize("what", CHANGES)
def test_a_receipt_with_anything_changed_is_rejected(
    school: Conn, signer: Signer, keys: Keys, what: str
) -> None:
    receipts = anchored(school, signer).receipts
    receipt = next(one for one in receipts.values() if len(one.proof) > 1)
    wrong = CHANGES[what](receipt)
    assert problem_with(receipt, keys) is None
    assert problem_with(wrong, keys) is not None
    with pytest.raises(ReceiptRejected):
        verify_with_receipts(school, wrong.stream, [wrong], keys)
    with pytest.raises(ReceiptRejected):
        verify_with_receipts(school, receipt.stream, [receipt, wrong], keys)


def test_a_receipt_of_another_stream_says_nothing(school: Conn, signer: Signer, keys: Keys) -> None:
    receipts = anchored(school, signer).receipts
    with pytest.raises(ReceiptRejected, match="another stream"):
        verify_with_receipts(school, "class-7a", [receipts["class-7b"]], keys)


def test_two_receipts_that_contradict_each_other_are_an_alarm(
    school: Conn, signer: Signer, keys: Keys
) -> None:
    good = anchored(school, signer).receipts["class-7a"]
    bad = sign_together(signer, {"class-7a": Head(4, bytes(32))}, TEN)["class-7a"]
    assert problem_with(bad, keys) is None
    for receipts in ([good, bad], [bad, good]):
        with pytest.raises(ReceiptRejected, match="different hashes"):
            verify_with_receipts(school, "class-7a", receipts, keys)


def test_a_signature_for_a_root_is_none_for_an_anchor(
    school: Conn, signer: Signer, keys: Keys
) -> None:
    signed = anchored(school, signer).receipts["class-7a"].signed
    head = verify(school, "class-7a")
    lifted = Anchor(
        "class-7a", head.seq, head.entry_hash, signed.at, signed.key_id, signed.signature
    )
    assert isinstance(check_all(school, [lifted], keys)["class-7a"], AnchorRejected)


def test_what_is_hashed_and_signed_can_be_rebuilt_by_hand(signer: Signer) -> None:
    receipt = sign_together(signer, {"class-7a": Head(4, bytes(32))}, TEN)["class-7a"]
    leaf = f'{{"head":"{"0" * 64}","salt":"{receipt.salt.hex()}","seq":4,"stream":"class-7a"}}'
    root = hashlib.sha256(b"\x00" + leaf.encode()).digest()
    assert receipt.signed.root == root
    statement = f'{{"at":"2026-12-29T10:00:00Z","root":"{root.hex()}","size":1}}'
    signer.public_key.verify(receipt.signed.signature, b"root\x00" + statement.encode())


def test_a_signed_receipt_about_entry_0_is_rejected(
    school: Conn, signer: Signer, keys: Keys
) -> None:
    receipt = sign_together(signer, {"class-7a": Head(0, bytes(32))}, TEN)["class-7a"]
    with pytest.raises(ReceiptRejected, match="cannot exist"):
        verify_with_receipts(school, "class-7a", [receipt], keys)


def test_the_neighbours_in_a_proof_cannot_be_guessed(school: Conn, signer: Signer) -> None:
    first, second = anchored(school, signer).receipts, anchored(school, signer).receipts
    for name in CLASSES:
        assert first[name].head == second[name].head
        assert set(first[name].proof).isdisjoint(second[name].proof)


def test_an_empty_school_has_nothing_to_sign(observer: Conn, signer: Signer) -> None:
    assert anchored(observer, signer) == RootRun({}, {})


def test_a_key_that_no_checker_has_signs_nothing(school: Conn, signer: Signer) -> None:
    with pytest.raises(ValueError, match="not among the public keys"):
        anchor_together(school, signer, {}, [])
