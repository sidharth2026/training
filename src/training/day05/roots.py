"""A5.5 · One signature over many streams, and a receipt for each of them."""

import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from training.day02.transactions import Conn
from training.day05.anchors import Checked, Signer, in_utc, message_for, utc_now
from training.day05.canonical import JsonValue, NotCanonicalisable, canonical_json
from training.day05.merkle import inclusion_proof, merkle_root, root_from_proof
from training.day05.register import ChainBroken, Head, UnknownStream, streams_in, verify
from training.day05.trusted_keys import PublicKeys, signature_problem

PURPOSE: Final = b"root"
SALT_BYTES: Final = 16


@dataclass(frozen=True, slots=True)
class SignedRoot:
    size: int
    root: bytes
    at: str
    key_id: str
    signature: bytes


@dataclass(frozen=True, slots=True)
class Receipt:
    stream: str
    head: Head
    salt: bytes
    index: int
    proof: tuple[bytes, ...]
    signed: SignedRoot


class ReceiptRejected(ChainBroken):
    pass


@dataclass(frozen=True, slots=True)
class RootRun:
    receipts: dict[str, Receipt]
    refused: dict[str, ChainBroken]


def anchor_together(
    conn: Conn,
    signer: Signer,
    keys: PublicKeys,
    earlier: Iterable[Receipt],
    *,
    clock: Callable[[], datetime] = utc_now,
) -> RootRun:
    if signer.key_id not in keys:
        raise ValueError(f"the key {signer.key_id} is not among the public keys")
    by_stream: dict[str, list[Receipt]] = {stream: [] for stream in streams_in(conn)}
    for receipt in earlier:
        by_stream.setdefault(receipt.stream, []).append(receipt)
    heads: dict[str, Head] = {}
    refused: dict[str, ChainBroken] = {}
    for stream, receipts in by_stream.items():
        try:
            heads[stream] = verify_with_receipts(conn, stream, receipts, keys).head
        except ChainBroken as broken:
            refused[stream] = broken
        except UnknownStream:
            refused[stream] = ChainBroken(stream, 1, "removed while the check was running")
    signed = sign_together(signer, heads, clock()) if heads else {}
    for receipt in signed.values():
        if problem := problem_with(receipt, keys):
            raise ValueError(f"nothing is signed: {problem}")
    return RootRun(signed, refused)


def sign_together(signer: Signer, heads: Mapping[str, Head], at: datetime) -> dict[str, Receipt]:
    salts = {stream: secrets.token_bytes(SALT_BYTES) for stream in heads}
    leaves = [_leaf(stream, head, salts[stream]) for stream, head in heads.items()]
    size, root, at_text = len(leaves), merkle_root(leaves), in_utc(at)
    signature = signer.sign_statement(PURPOSE, _statement(size, root, at_text))
    signed = SignedRoot(size, root, at_text, signer.key_id, signature)
    return {
        stream: Receipt(
            stream, head, salts[stream], index, tuple(inclusion_proof(leaves, index)), signed
        )
        for index, (stream, head) in enumerate(heads.items())
    }


def verify_with_receipts(
    conn: Conn, stream: str, receipts: Iterable[Receipt], keys: PublicKeys
) -> Checked:
    known: dict[int, bytes] = {}
    for receipt in receipts:
        seq, entry_hash = receipt.head.seq, receipt.head.entry_hash
        if receipt.stream != stream:
            raise ReceiptRejected(stream, seq, "its receipt is about another stream")
        if problem := problem_with(receipt, keys):
            raise ReceiptRejected(stream, seq, problem)
        if known.setdefault(seq, entry_hash) != entry_hash:
            raise ReceiptRejected(stream, seq, "two good receipts name different hashes")
    return Checked(verify(conn, stream, known=known), max(known, default=0))


def problem_with(receipt: Receipt, keys: PublicKeys) -> str | None:
    signed = receipt.signed
    key = keys.get(signed.key_id)
    if key is None:
        return "its receipt is signed with a key that is not known"
    if receipt.head.seq < 1:
        return "its receipt is about an entry that cannot exist"
    try:
        statement = _statement(signed.size, signed.root, signed.at)
        message = message_for(PURPOSE, statement)
        leaf = _leaf(receipt.stream, receipt.head, receipt.salt)
    except NotCanonicalisable:
        return "its receipt has a signature that does not fit"
    if problem := signature_problem(key, signed.at, signed.signature, message):
        return f"its receipt {problem}"
    try:
        root = root_from_proof(leaf, receipt.index, signed.size, receipt.proof)
    except (IndexError, ValueError):
        return "its receipt has a proof that cannot belong to this place"
    return None if root == signed.root else "its receipt does not lead to the signed root"


def _leaf(stream: str, head: Head, salt: bytes) -> bytes:
    return canonical_json(
        {"stream": stream, "seq": head.seq, "head": head.entry_hash.hex(), "salt": salt.hex()}
    )


def _statement(size: int, root: bytes, at: str) -> JsonValue:
    return {"size": size, "root": root.hex(), "at": at}
