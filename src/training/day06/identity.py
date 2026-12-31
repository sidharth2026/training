"""A6.5 · An approver proves who they are: with a password, and a code that works once."""

import hmac
import logging
import re
import secrets
import struct
import threading
import unicodedata
from base64 import b32encode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from urllib.parse import quote

import psycopg
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import SecretStr

from training.day02.transactions import Conn
from training.day03.errors import without_data

INTERVAL_S: Final = 30
DIGITS: Final = 6
INTERVALS_EITHER_SIDE: Final = 1
SECRET_BYTES: Final = 20
SHORTEST_PASSWORD: Final = 12
LONGEST_PASSWORD: Final = 1000
MOST_ATTEMPTS: Final = 5
ATTEMPTS_COUNT_FOR: Final = timedelta(minutes=15)
HASHES_AT_ONCE: Final = 4

_CODE = re.compile(rf"[0-9]{{{DIGITS}}}")
_log = logging.getLogger(__name__)

ADD_APPROVER: Final = """
INSERT INTO approvers (name, password_hash, totp_secret) VALUES (%s, %s, %s)
ON CONFLICT (name) DO NOTHING
RETURNING name
"""

COUNT_ATTEMPT: Final = """
UPDATE approvers
   SET attempts = CASE WHEN counting_since > %(now)s - %(window)s THEN attempts + 1 ELSE 1 END,
       counting_since =
           CASE WHEN counting_since > %(now)s - %(window)s THEN counting_since ELSE %(now)s END
 WHERE name = %(name)s
RETURNING password_hash, totp_secret, last_interval, attempts
"""

FORGET_ATTEMPTS: Final = "UPDATE approvers SET attempts = 0 WHERE name = %s"

USE_CODE: Final = """
UPDATE approvers SET last_interval = %s WHERE name = %s AND last_interval < %s RETURNING name
"""

STORE_HASH: Final = "UPDATE approvers SET password_hash = %s WHERE name = %s"


class NotProven(Exception):
    def __init__(self) -> None:
        super().__init__("APPROVER_NOT_PROVEN")


@dataclass(frozen=True, slots=True)
class Proof:
    name: str
    interval: int


class Approvers:
    def __init__(self, hasher: PasswordHasher | None = None) -> None:
        self._hasher = hasher or PasswordHasher()
        self._hash_of_nobody = self._hasher.hash(secrets.token_bytes(SECRET_BYTES))
        self._a_few_at_once = threading.BoundedSemaphore(HASHES_AT_ONCE)

    def enrol(self, conn: Conn, name: str, password: SecretStr) -> bytes:
        text = password.get_secret_value()
        if not SHORTEST_PASSWORD <= len(text) <= LONGEST_PASSWORD:
            raise ValueError(f"a password has {SHORTEST_PASSWORD} to {LONGEST_PASSWORD} characters")
        secret = secrets.token_bytes(SECRET_BYTES)
        password_hash = self._hasher.hash(_password_bytes(password))
        with _errors_without_rows():
            added = conn.execute(ADD_APPROVER, (name, password_hash, secret)).fetchone()
        if added is None:
            raise ValueError(f"{name} is enrolled already")
        return secret

    def prove(
        self, conn: Conn, name: str, password: SecretStr, code: SecretStr, now: datetime
    ) -> Proof:
        with _errors_without_rows():
            found = conn.execute(
                COUNT_ATTEMPT, {"name": name, "now": now, "window": ATTEMPTS_COUNT_FOR}
            ).fetchone()
        nobody = (self._hash_of_nobody, secrets.token_bytes(SECRET_BYTES), 0, 0)
        password_hash, secret, last_interval, attempts = found or nobody
        is_password = self._is_password(password_hash, password)
        interval = _interval_of(secret, code, now)
        reasons = {
            "not enrolled": found is None,
            "too many attempts": attempts > MOST_ATTEMPTS,
            "wrong password": not is_password,
            "wrong code": interval is None,
            "code used before": interval is not None and interval <= last_interval,
        }
        if any(reasons.values()) or interval is None:
            reason = next(reason for reason, applies in reasons.items() if applies)
            _log.warning("the approver %s is not proven: %s", name, reason)
            raise NotProven
        with _errors_without_rows():
            conn.execute(FORGET_ATTEMPTS, (name,))
            if self._hasher.check_needs_rehash(password_hash):
                conn.execute(STORE_HASH, (self._hasher.hash(_password_bytes(password)), name))
        return Proof(name, interval)

    def _is_password(self, password_hash: str, password: SecretStr) -> bool:
        with self._a_few_at_once:
            try:
                return self._hasher.verify(password_hash, _password_bytes(password))
            except VerifyMismatchError:
                return False


def use_code(conn: Conn, proof: Proof) -> None:
    with _errors_without_rows():
        used = conn.execute(USE_CODE, (proof.interval, proof.name, proof.interval)).fetchone()
    if used is None:
        _log.warning("the approver %s is not proven: code used before", proof.name)
        raise NotProven


def code_for(secret: bytes, interval: int, digits: int = DIGITS) -> str:
    digest = hmac.digest(secret, struct.pack(">Q", interval), "sha1")
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4]) & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def interval_at(now: datetime) -> int:
    return int(now.timestamp()) // INTERVAL_S


def address_for_an_app(name: str, secret: bytes) -> str:
    label = quote(f"Expenses:{name}", safe=":")
    return f"otpauth://totp/{label}?secret={b32encode(secret).decode()}&issuer=Expenses"


@contextmanager
def _errors_without_rows() -> Iterator[None]:
    try:
        yield
    except psycopg.Error as error:
        raise RuntimeError(f"the table of approvers: {without_data(error)}") from None


def _interval_of(secret: bytes, code: SecretStr, now: datetime) -> int | None:
    given = code.get_secret_value()
    if _CODE.fullmatch(given) is None:
        given = ""
    current = interval_at(now)
    nearby = range(current - INTERVALS_EITHER_SIDE, current + INTERVALS_EITHER_SIDE + 1)
    fitting = [one for one in nearby if hmac.compare_digest(code_for(secret, one), given)]
    return max(fitting, default=None)


def _password_bytes(password: SecretStr) -> bytes:
    text = unicodedata.normalize("NFC", password.get_secret_value())
    return text.encode("utf-8", "surrogatepass")
