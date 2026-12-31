"""A6.1 and A6.6 · Signed tokens: made by hand, and trusted only after every check."""

import base64
import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Final, NoReturn

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from training.day05.canonical import JsonValue, canonical_json
from training.day05.trusted_keys import PublicKey, PublicKeys, TrustedKey

LONGEST_TOKEN: Final = 8192
LEEWAY: Final = timedelta(seconds=30)
EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)
MICROSECOND: Final = timedelta(microseconds=1)
SECOND: Final = 1_000_000

_log = logging.getLogger(__name__)


class TokenInvalid(Exception):
    code: Final = "TOKEN_INVALID"

    def __init__(self) -> None:
        super().__init__(self.code)


class _Refused(Exception):
    pass


class TokenSigner:
    def __init__(self, private_key: Ed25519PrivateKey, kid: str) -> None:
        canonical_json(kid)
        if not kid:
            raise ValueError("a key needs an id")
        self._private_key = private_key
        self.kid = kid

    def __repr__(self) -> str:
        return f"TokenSigner(kid={self.kid!r})"

    def __reduce__(self) -> NoReturn:
        raise TypeError("a TokenSigner holds a private key and cannot be pickled")

    def sign(self, claims: Mapping[str, JsonValue]) -> str:
        payload = canonical_json(dict(claims))
        if name := _malformed_claim(claims):
            raise ValueError(f"every verifier would refuse the claim {name!r}")
        algorithm = _algorithm_of(self._private_key.public_key())
        header = canonical_json({"alg": algorithm, "kid": self.kid, "typ": "JWT"})
        signed_text = f"{_encode(header)}.{_encode(payload)}"
        signature = self._private_key.sign(signed_text.encode("ascii"))
        token = f"{signed_text}.{_encode(signature)}"
        if len(token) > LONGEST_TOKEN:
            raise ValueError(f"the token would be longer than {LONGEST_TOKEN} characters")
        return token


def verify(
    token: str,
    keys: PublicKeys,
    *,
    issuer: str,
    audience: str,
    now: datetime,
    leeway: timedelta = LEEWAY,
    life: timedelta | None = None,
) -> dict[str, JsonValue]:
    if now.utcoffset() is None:
        raise ValueError("the time needs a zone")
    if leeway < timedelta(0):
        raise ValueError("the leeway must not be negative")
    if not issuer or not audience:
        raise ValueError("the issuer and the audience must not be empty")
    if life is None and any(isinstance(key, TrustedKey) for key in keys.values()):
        raise ValueError("a key with a period needs to know how long a token lives")
    claims = _checked_claims(token, keys, issuer, audience, now, leeway, life)
    del token
    if claims is None:
        raise TokenInvalid
    return claims


def _checked_claims(
    token: str,
    keys: PublicKeys,
    issuer: str,
    audience: str,
    now: datetime,
    leeway: timedelta,
    life: timedelta | None,
) -> dict[str, JsonValue] | None:
    try:
        payload, key = _signed_payload(token, keys)
        claims = _json_object(payload, "payload is not a JSON object")
        _check_claims(claims, issuer, audience, now, leeway)
        if life is not None:
            _check_period(claims, key, life)
    except _Refused as refusal:
        _log.warning("token refused: %s", str(refusal))
        return None
    return claims


def _signed_payload(token: str, keys: PublicKeys) -> tuple[bytes, PublicKey]:
    if len(token) > LONGEST_TOKEN:
        raise _Refused("too long")
    segments = token.split(".")
    if len(segments) != 3:
        raise _Refused("not a compact token")
    raw_header, payload, signature = (_decode(segment) for segment in segments)
    header = _json_object(raw_header, "header is not a JSON object")
    if "crit" in header or "b64" in header:
        raise _Refused("critical extension")
    kid = header.get("kid")
    key = keys.get(kid) if type(kid) is str else None
    if key is None:
        raise _Refused("unknown key id")
    public_key = key.public_key if isinstance(key, TrustedKey) else key
    if header.get("alg") != _algorithm_of(public_key):
        raise _Refused("unexpected algorithm")
    try:
        public_key.verify(signature, f"{segments[0]}.{segments[1]}".encode("ascii"))
    except InvalidSignature:
        raise _Refused("signature does not verify") from None
    return payload, key


def _check_claims(
    claims: dict[str, JsonValue], issuer: str, audience: str, now: datetime, leeway: timedelta
) -> None:
    if claims.get("iss") != issuer:
        raise _Refused("another issuer")
    if claims.get("aud") != audience:
        raise _Refused("another audience")
    if not _is_text(claims.get("jti")) or type(claims.get("sub", "")) is not str:
        raise _Refused("malformed claim")
    at, tolerated = _microseconds(now), leeway // MICROSECOND
    expires = claims.get("exp")
    if type(expires) is not int or at - tolerated >= expires * SECOND:
        raise _Refused("expired or without expiry")
    for name in {"nbf", "iat"} & claims.keys():
        begins = claims[name]
        if type(begins) is not int or begins * SECOND > at + tolerated:
            raise _Refused("not valid yet")


def _check_period(claims: dict[str, JsonValue], key: PublicKey, life: timedelta) -> None:
    expires = claims["exp"]
    if isinstance(key, Ed25519PublicKey) or type(expires) is not int:
        return
    signed = expires * SECOND - life // MICROSECOND
    has_begun = key.valid_from is None or signed >= _microseconds(key.valid_from)
    has_ended = key.valid_until is not None and signed >= _microseconds(key.valid_until) + SECOND
    if has_ended or not has_begun:
        raise _Refused("signed outside the period of its key")


def _microseconds(at: datetime) -> int:
    return (at - EPOCH) // MICROSECOND


def _malformed_claim(claims: Mapping[str, JsonValue]) -> str | None:
    for name in ("iss", "aud", "jti"):
        if not _is_text(claims.get(name)):
            return name
    if type(claims.get("sub", "")) is not str:
        return "sub"
    for name in ("exp", *sorted({"nbf", "iat"} & claims.keys())):
        if type(claims.get(name)) is not int:
            return name
    return None


def _is_text(value: JsonValue) -> bool:
    return type(value) is str and value != ""


def _algorithm_of(_: Ed25519PublicKey) -> str:
    return "EdDSA"


def _encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(segment: str) -> bytes:
    try:
        raw = base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise _Refused("not a compact token") from None
    if _encode(raw) != segment:
        raise _Refused("not a compact token")
    return raw


def _json_object(raw: bytes, otherwise: str) -> dict[str, JsonValue]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_without_repeats)
        canonical_json(value)
    except (ValueError, TypeError, RecursionError):
        raise _Refused(otherwise) from None
    if type(value) is not dict:
        raise _Refused(otherwise)
    return value


def _without_repeats(pairs: list[tuple[str, JsonValue]]) -> dict[str, JsonValue]:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise ValueError("a member is there twice")
    return members
