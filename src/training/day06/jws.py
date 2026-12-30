"""A compact JWS with Ed25519, written out by hand to show every step."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


class TokenError(Exception):
    """The token must not be trusted. The message says why, for the log, not for the caller."""


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    try:
        raw = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TokenError("segment is not base64url") from exc
    if b64url(raw) != text:
        raise TokenError("segment is not canonical base64url")  # one value, one spelling
    return raw


def _compact(value: Mapping[str, Any]) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode("utf-8")


def sign(claims: Mapping[str, Any], key: Ed25519PrivateKey, kid: str) -> str:
    header = {"alg": "EdDSA", "kid": kid, "typ": "JWT"}
    signing_input = f"{b64url(_compact(header))}.{b64url(_compact(claims))}"
    signature = key.sign(signing_input.encode("ascii"))
    return f"{signing_input}.{b64url(signature)}"


def verify(
    token: str,
    keys: Mapping[str, Ed25519PublicKey],
    *,
    audience: str,
    now: datetime,
    leeway_s: int = 30,
) -> dict[str, Any]:
    parts = token.split(".")
    if len(parts) != 3:
        raise TokenError("expected three segments")
    header_b64, payload_b64, signature_b64 = parts
    try:
        header = json.loads(b64url_decode(header_b64))
    except ValueError as exc:
        raise TokenError("header is not JSON") from exc
    if not isinstance(header, dict) or header.get("alg") != "EdDSA":
        raise TokenError("unexpected algorithm")  # 1. the verifier chooses the algorithm
    key = keys.get(str(header.get("kid")))
    if key is None:
        raise TokenError("unknown key id")  # 2. the verifier chooses the key
    try:
        key.verify(b64url_decode(signature_b64), f"{header_b64}.{payload_b64}".encode("ascii"))
    except InvalidSignature as exc:
        raise TokenError("signature does not verify") from exc  # 3. only now read the claims
    try:
        claims = json.loads(b64url_decode(payload_b64))
    except ValueError as exc:
        raise TokenError("payload is not JSON") from exc
    if not isinstance(claims, dict):
        raise TokenError("payload is not an object")
    if claims.get("aud") != audience:
        raise TokenError("token was issued for a different audience")
    expires = claims.get("exp")
    if not isinstance(expires, int) or now.timestamp() > expires + leeway_s:
        raise TokenError("token has expired or has no expiry")
    return claims
