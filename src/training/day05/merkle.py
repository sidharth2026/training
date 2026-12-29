"""A5.5 · Merkle tree hash and inclusion proofs, laid out as in RFC 6962."""

import hashlib
from collections.abc import Sequence
from typing import Final

HASH_BYTES: Final = 32


def leaf_hash(data: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + data).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _split(count: int) -> int:
    """The largest power of two strictly less than count."""
    return 1 << ((count - 1).bit_length() - 1)


def merkle_root(leaves: Sequence[bytes]) -> bytes:
    if not leaves:
        return hashlib.sha256(b"").digest()
    if len(leaves) == 1:
        return leaf_hash(leaves[0])
    k = _split(len(leaves))
    return node_hash(merkle_root(leaves[:k]), merkle_root(leaves[k:]))


def inclusion_proof(leaves: Sequence[bytes], index: int) -> list[bytes]:
    """The sibling hashes needed to rebuild the root from leaves[index], lowest first."""
    if not 0 <= index < len(leaves):
        raise IndexError(index)
    if len(leaves) == 1:
        return []
    k = _split(len(leaves))
    if index < k:
        return [*inclusion_proof(leaves[:k], index), merkle_root(leaves[k:])]
    return [*inclusion_proof(leaves[k:], index - k), merkle_root(leaves[:k])]


def root_from_proof(leaf: bytes, index: int, size: int, proof: Sequence[bytes]) -> bytes:
    if not 0 <= index < size:
        raise IndexError(index)
    is_on_the_right: list[bool] = []
    while size > 1:
        k = _split(size)
        is_on_the_right.append(index >= k)
        index, size = (index - k, size - k) if index >= k else (index, k)
    if len(proof) != len(is_on_the_right):
        raise ValueError(f"this place needs {len(is_on_the_right)} hashes, not {len(proof)}")
    if any(len(sibling) != HASH_BYTES for sibling in proof):
        raise ValueError(f"every hash in a proof has {HASH_BYTES} bytes")
    current = leaf_hash(leaf)
    for sibling, right in zip(proof, reversed(is_on_the_right), strict=True):
        current = node_hash(sibling, current) if right else node_hash(current, sibling)
    return current
