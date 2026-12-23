"""A3.2 · Idempotency keys: who was first, and what they were answered."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from psycopg.types.json import Jsonb

from training.day02.transactions import Conn


@dataclass(frozen=True, slots=True)
class Fresh:
    pass


@dataclass(frozen=True, slots=True)
class Replay:
    status_code: int
    body: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Mismatch:
    pass


@dataclass(frozen=True, slots=True)
class InProgress:
    pass


type Claim = Fresh | Replay | Mismatch | InProgress


def hash_request(request: Mapping[str, Any]) -> bytes:
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).digest()


def claim_key(conn: Conn, client_id: str, key: str, request_hash: bytes) -> Claim:
    while True:
        inserted = conn.execute(
            "INSERT INTO idempotency_keys (client_id, key, request_hash) VALUES (%s, %s, %s)"
            " ON CONFLICT (client_id, key) DO NOTHING RETURNING key",
            (client_id, key, request_hash),
        ).fetchone()
        if inserted is not None:
            return Fresh()
        row = conn.execute(
            "SELECT request_hash, response_code, response_body FROM idempotency_keys"
            " WHERE client_id = %s AND key = %s",
            (client_id, key),
        ).fetchone()
        if row is not None:
            break
    stored_hash, status_code, body = row
    if stored_hash != request_hash:
        return Mismatch()
    if status_code is None:
        return InProgress()
    return Replay(status_code, body)


def stored_answer(conn: Conn, client_id: str, key: str) -> Replay:
    row = conn.execute(
        "SELECT response_code, response_body FROM idempotency_keys"
        " WHERE client_id = %s AND key = %s AND response_code IS NOT NULL",
        (client_id, key),
    ).fetchone()
    if row is None:
        raise LookupError("no answer stored under this idempotency key")
    return Replay(*row)


def store_answer(
    conn: Conn, client_id: str, key: str, status_code: int, body: Mapping[str, Any]
) -> Replay:
    row = conn.execute(
        "UPDATE idempotency_keys SET response_code = %s, response_body = %s"
        " WHERE client_id = %s AND key = %s RETURNING response_code, response_body",
        (status_code, Jsonb(body), client_id, key),
    ).fetchone()
    if row is None:
        raise LookupError("no such idempotency key")
    return Replay(*row)
