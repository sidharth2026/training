"""A4.1 and A4.7 · Holding tickets while they are being paid for."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from psycopg import errors

from training.day02.transactions import Conn, run_with_retry

type HoldState = Literal["held", "confirmed", "released", "in_doubt"]


@dataclass(frozen=True, slots=True)
class Hold:
    hold_id: int
    request_id: str
    quantity: int
    state: HoldState
    expires_at: datetime


class InsufficientCapacity(Exception):
    pass


class RequestMismatch(Exception):
    pass


class IllegalTransition(Exception):
    pass


class PaymentAlreadyStarted(IllegalTransition):
    pass


class RenewalsUsedUp(IllegalTransition):
    pass


RENEWAL: Final = timedelta(minutes=5)
MAX_RENEWALS: Final = 3


LOCK_EVENT: Final = "SELECT capacity FROM events WHERE event_id = %s FOR UPDATE"

FIND_HOLD: Final = """
SELECT event_id, hold_id, quantity, state, expires_at FROM holds WHERE request_id = %s
"""

COUNT_TAKEN: Final = """
SELECT coalesce(sum(quantity), 0) FROM holds WHERE event_id = %s AND state <> 'released'
"""

STORE_HOLD: Final = """
INSERT INTO holds (event_id, request_id, quantity, state, expires_at)
VALUES (%s, %s, %s, 'held', clock_timestamp() + %s)
RETURNING hold_id, expires_at
"""

START_PAYMENT: Final = """
UPDATE holds
   SET payment_started_at = clock_timestamp()
 WHERE request_id = %s
   AND state = 'held'
   AND payment_started_at IS NULL
   AND expires_at > clock_timestamp()
RETURNING hold_id
"""

RENEW: Final = """
UPDATE holds
   SET expires_at = greatest(expires_at, clock_timestamp() + %(renewal)s),
       renewals = renewals + 1
 WHERE request_id = %(request_id)s
   AND state = 'held'
   AND payment_started_at IS NULL
   AND renewals < %(max_renewals)s
   AND expires_at > clock_timestamp()
RETURNING expires_at
"""

CONFIRM: Final = """
UPDATE holds
   SET state = 'confirmed', resolved_at = clock_timestamp()
 WHERE request_id = %s
   AND state IN ('held', 'in_doubt')
RETURNING hold_id
"""

CLOSE_RECONCILIATION: Final = """
UPDATE reconciliations
   SET resolved_at = clock_timestamp(),
       resolution = 'confirmed',
       evidence = 'payment confirmed late'
 WHERE hold_id = %s
   AND resolved_at IS NULL
"""

RELEASE: Final = """
UPDATE holds
   SET state = 'released', resolved_at = clock_timestamp(), evidence = %(evidence)s::text
 WHERE request_id = %(request_id)s
   AND state = 'held'
   AND (payment_started_at IS NULL OR %(evidence)s::text IS NOT NULL)
RETURNING hold_id
"""

LOOK_AT_HOLD: Final = """
SELECT state, payment_started_at IS NOT NULL, expires_at > clock_timestamp()
  FROM holds
 WHERE request_id = %s
"""


def reserve(conn: Conn, event_id: int, request_id: str, quantity: int, lease: timedelta) -> Hold:
    if not request_id.strip():
        raise ValueError("the request id must not be blank")
    if quantity < 1:
        raise ValueError("the quantity must be at least 1")
    if lease <= timedelta(0):
        raise ValueError("the lease must be longer than zero")

    def work(conn: Conn) -> Hold:
        event = conn.execute(LOCK_EVENT, (event_id,)).fetchone()
        existing = conn.execute(FIND_HOLD, (request_id,)).fetchone()
        if existing is not None:
            held_event, hold_id, held_quantity, state, expires_at = existing
            if (held_event, held_quantity) != (event_id, quantity):
                raise RequestMismatch(f"{request_id}: already used for another purchase")
            return Hold(hold_id, request_id, quantity, state, expires_at)
        if event is None:
            raise LookupError(f"no event {event_id}")
        taken = conn.execute(COUNT_TAKEN, (event_id,)).fetchone()
        assert taken is not None
        if taken[0] + quantity > event[0]:
            raise InsufficientCapacity(f"event {event_id}: {taken[0]} of {event[0]} are taken")
        stored = conn.execute(STORE_HOLD, (event_id, request_id, quantity, lease)).fetchone()
        assert stored is not None
        return Hold(stored[0], request_id, quantity, "held", stored[1])

    try:
        return run_with_retry(conn, work, isolation="READ COMMITTED")
    except errors.UniqueViolation as exc:
        raise RequestMismatch(f"{request_id}: just used for another event") from exc


def start_payment(conn: Conn, request_id: str) -> None:
    def work(conn: Conn) -> None:
        if conn.execute(START_PAYMENT, (request_id,)).fetchone() is not None:
            return
        state, started, lease_runs = _look_at(conn, request_id)
        if state == "held" and started and lease_runs:
            raise PaymentAlreadyStarted(f"{request_id}: a payment was already started")
        if state == "held":
            raise IllegalTransition(f"{request_id}: the lease has ended")
        raise IllegalTransition(f"{request_id}: cannot start a payment when {state}")

    run_with_retry(conn, work, isolation="READ COMMITTED")


def renew(conn: Conn, request_id: str) -> datetime:
    def work(conn: Conn) -> datetime:
        limits = {"request_id": request_id, "renewal": RENEWAL, "max_renewals": MAX_RENEWALS}
        renewed = conn.execute(RENEW, limits).fetchone()
        if renewed is not None:
            expires_at: datetime = renewed[0]
            return expires_at
        state, started, lease_runs = _look_at(conn, request_id)
        if state != "held":
            raise IllegalTransition(f"{request_id}: cannot renew when {state}")
        if not lease_runs:
            raise IllegalTransition(f"{request_id}: the lease has ended")
        if started:
            raise PaymentAlreadyStarted(f"{request_id}: a payment was already started")
        raise RenewalsUsedUp(f"{request_id}: renewed {MAX_RENEWALS} times already")

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def confirm(conn: Conn, request_id: str) -> None:
    def work(conn: Conn) -> None:
        confirmed = conn.execute(CONFIRM, (request_id,)).fetchone()
        if confirmed is not None:
            conn.execute(CLOSE_RECONCILIATION, (confirmed[0],))
            return
        state, _, _ = _look_at(conn, request_id)
        if state != "confirmed":
            raise IllegalTransition(f"{request_id}: cannot confirm when {state}")

    run_with_retry(conn, work, isolation="READ COMMITTED")


def release(conn: Conn, request_id: str, *, evidence: str | None = None) -> None:
    known = evidence if evidence and evidence.strip() else None

    def work(conn: Conn) -> None:
        if conn.execute(RELEASE, {"request_id": request_id, "evidence": known}).fetchone():
            return
        state, _, _ = _look_at(conn, request_id)
        if state == "held":
            raise IllegalTransition(f"{request_id}: a payment was started, so evidence is needed")
        if state != "released":
            raise IllegalTransition(f"{request_id}: cannot release when {state}")

    run_with_retry(conn, work, isolation="READ COMMITTED")


def _look_at(conn: Conn, request_id: str) -> tuple[HoldState, bool, bool]:
    row = conn.execute(LOOK_AT_HOLD, (request_id,)).fetchone()
    if row is None:
        raise LookupError(f"no hold for request {request_id}")
    return row[0], row[1], row[2]
