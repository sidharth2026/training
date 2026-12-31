"""A6.2 · A copy of verify with holes that can be opened one at a time, for the tests only."""

import base64
import hashlib
import hmac
import logging
import sqlite3
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from training.day05.canonical import JsonValue
from training.day06 import tokens
from training.day06.tokens import TokenInvalid

_Refused = tokens._Refused
_log = logging.getLogger(tokens.__name__)


class Hole(StrEnum):
    UNSIGNED_IS_FINE = "alg none needs no signature"
    HEADER_PICKS_THE_ALGORITHM = "HS256 is checked with the public key as its secret"
    KEY_FROM_THE_HEADER = "a jwk in the header is used"
    KID_IS_A_FILE_NAME = "the key is read from the file that kid names"
    KID_IN_A_QUERY = "kid is joined into a query"
    CLAIMS_BEFORE_SIGNATURE = "the claims are looked at first"
    WRONG_SIGNATURE_IS_FINE = "a wrong signature is overlooked"
    ANY_ISSUER = "the issuer is not compared"
    ANY_AUDIENCE = "the audience is not compared"
    NO_AUDIENCE_IS_FINE = "a missing audience fits everywhere"
    NO_EXPIRY_IS_FINE = "a missing expiry means for ever"
    EXPIRY_MAY_BE_TEXT = "the expiry is turned into a number first"
    EXPIRED_IS_FINE = "the expiry is not compared"
    MANY_SPELLINGS = "spare bits of base64 are ignored"


def verify(
    token: str,
    keys: Mapping[str, Ed25519PublicKey],
    *,
    issuer: str,
    audience: str,
    now: datetime,
    leeway: timedelta = tokens.LEEWAY,
    holes: Collection[Hole],
    key_folder: Path,
) -> dict[str, JsonValue]:
    claims = None
    try:
        payload = _signed_payload(token, keys, holes, key_folder, issuer, audience, now, leeway)
        claims = tokens._json_object(payload, "payload is not a JSON object")
        _check_claims(claims, issuer, audience, now, leeway, holes)
    except _Refused as refusal:
        _log.warning("token refused: %s", str(refusal))
        claims = None
    if claims is None:
        raise TokenInvalid
    return claims


def _signed_payload(
    token: str,
    keys: Mapping[str, Ed25519PublicKey],
    holes: Collection[Hole],
    key_folder: Path,
    issuer: str,
    audience: str,
    now: datetime,
    leeway: timedelta,
) -> bytes:
    if len(token) > tokens.LONGEST_TOKEN:
        raise _Refused("too long")
    segments = token.split(".")
    if len(segments) != 3:
        raise _Refused("not a compact token")
    raw_header, payload, signature = (_decode(segment, holes) for segment in segments)
    header = tokens._json_object(raw_header, "header is not a JSON object")
    if Hole.CLAIMS_BEFORE_SIGNATURE in holes:
        claims = tokens._json_object(payload, "payload is not a JSON object")
        _check_claims(claims, issuer, audience, now, leeway, holes)
    if "crit" in header or "b64" in header:
        raise _Refused("critical extension")
    kid = header.get("kid")
    key = keys.get(kid) if type(kid) is str else None
    if key is None:
        key = _key_that_the_token_chose(header, keys, holes, key_folder)
    if key is None:
        raise _Refused("unknown key id")
    if Hole.UNSIGNED_IS_FINE in holes and header.get("alg") == "none":
        return payload
    signed_text = f"{segments[0]}.{segments[1]}".encode("ascii")
    if Hole.HEADER_PICKS_THE_ALGORITHM in holes and header.get("alg") == "HS256":
        if _is_hs256_with_the_public_key(signed_text, signature, key):
            return payload
        raise _Refused("signature does not verify")
    if header.get("alg") != "EdDSA":
        raise _Refused("unexpected algorithm")
    try:
        key.verify(signature, signed_text)
    except InvalidSignature:
        if Hole.WRONG_SIGNATURE_IS_FINE not in holes:
            raise _Refused("signature does not verify") from None
    return payload


def _key_that_the_token_chose(
    header: dict[str, JsonValue],
    keys: Mapping[str, Ed25519PublicKey],
    holes: Collection[Hole],
    key_folder: Path,
) -> Ed25519PublicKey | None:
    kid, jwk = str(header.get("kid")), header.get("jwk")
    if Hole.KEY_FROM_THE_HEADER in holes and isinstance(jwk, dict):
        return Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(f"{jwk['x']}="))
    if Hole.KID_IS_A_FILE_NAME in holes and (key_folder / kid).is_file():
        return Ed25519PublicKey.from_public_bytes((key_folder / kid).read_bytes())
    if Hole.KID_IN_A_QUERY in holes:
        database = sqlite3.connect(":memory:")
        database.execute("CREATE TABLE keys (kid TEXT, public_key TEXT)")
        for known, key in keys.items():
            row = (known, key.public_bytes_raw().hex())
            database.execute("INSERT INTO keys VALUES (?, ?)", row)
        found = database.execute(f"SELECT public_key FROM keys WHERE kid = '{kid}'").fetchone()
        database.close()
        if found is not None:
            return Ed25519PublicKey.from_public_bytes(bytes.fromhex(found[0]))
    return None


def _is_hs256_with_the_public_key(
    signed_text: bytes, signature: bytes, key: Ed25519PublicKey
) -> bool:
    secrets = (
        key.public_bytes_raw(),
        key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo),
    )
    return any(
        hmac.compare_digest(hmac.digest(secret, signed_text, hashlib.sha256), signature)
        for secret in secrets
    )


def _check_claims(
    claims: dict[str, JsonValue],
    issuer: str,
    audience: str,
    now: datetime,
    leeway: timedelta,
    holes: Collection[Hole],
) -> None:
    if claims.get("iss") != issuer and Hole.ANY_ISSUER not in holes:
        raise _Refused("another issuer")
    audience_hole = Hole.ANY_AUDIENCE if "aud" in claims else Hole.NO_AUDIENCE_IS_FINE
    if claims.get("aud") != audience and audience_hole not in holes:
        raise _Refused("another audience")
    if not tokens._is_text(claims.get("jti")) or type(claims.get("sub", "")) is not str:
        raise _Refused("malformed claim")
    at = (now - tokens.EPOCH) // tokens.MICROSECOND
    tolerated = leeway // tokens.MICROSECOND
    expires = claims.get("exp")
    if Hole.EXPIRY_MAY_BE_TEXT in holes and type(expires) is str:
        expires = int(expires)
    if not ("exp" not in claims and Hole.NO_EXPIRY_IS_FINE in holes):
        if type(expires) is not int:
            raise _Refused("expired or without expiry")
        is_over = at - tolerated >= expires * tokens.SECOND
        if is_over and Hole.EXPIRED_IS_FINE not in holes:
            raise _Refused("expired or without expiry")
    for name in {"nbf", "iat"} & claims.keys():
        begins = claims[name]
        if type(begins) is not int or begins * tokens.SECOND > at + tolerated:
            raise _Refused("not valid yet")


def _decode(segment: str, holes: Collection[Hole]) -> bytes:
    if Hole.MANY_SPELLINGS not in holes:
        return tokens._decode(segment)
    try:
        return base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise _Refused("not a compact token") from None
