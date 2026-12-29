"""A5.6 · Public keys, each with the period in which its signatures count."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

OVERLAP: Final = timedelta(hours=1)
TIME: Final = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"

_TIME = re.compile(TIME)


@dataclass(frozen=True, slots=True)
class TrustedKey:
    public_key: Ed25519PublicKey
    valid_from: datetime | None = None
    valid_until: datetime | None = None

    def __post_init__(self) -> None:
        ends = [end for end in (self.valid_from, self.valid_until) if end is not None]
        if any(end.utcoffset() is None for end in ends):
            raise ValueError("the period of a key needs a zone")
        if len(ends) == 2 and ends[0] >= ends[1]:
            raise ValueError("the period of a key ends before it begins")

    def public_bytes_raw(self) -> bytes:
        return self.public_key.public_bytes_raw()


type PublicKey = Ed25519PublicKey | TrustedKey
type PublicKeys = Mapping[str, PublicKey]


def read_time(text: str) -> datetime:
    if _TIME.fullmatch(text) is None:
        raise ValueError("a time looks like 2026-12-29T10:00:00Z")
    return datetime.fromisoformat(text)


def counts_at(key: PublicKey, at: datetime) -> bool:
    if isinstance(key, Ed25519PublicKey):
        return True
    has_begun = key.valid_from is None or key.valid_from <= at
    return has_begun and (key.valid_until is None or at < key.valid_until)


def signature_problem(key: PublicKey, at: str, signature: bytes, message: bytes) -> str | None:
    public_key = key.public_key if isinstance(key, TrustedKey) else key
    try:
        public_key.verify(signature, message)
    except InvalidSignature:
        return "has a signature that does not fit"
    if isinstance(key, TrustedKey):
        try:
            is_in_time = counts_at(key, read_time(at))
        except ValueError:
            is_in_time = False
        if not is_in_time:
            return "was signed outside the period of its key"
    return None
