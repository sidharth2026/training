"""A4.4 · Settle holds in doubt: uv run python -m training.day04.reconciler"""

import argparse
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

import httpx
import psycopg
from pydantic import ValidationError

from training.day02.transactions import Conn
from training.day03.config import paystub_client
from training.day03.errors import without_data
from training.day03.payments import (
    Charge,
    Reply,
    charge_id_in,
    describe,
    look_up_charge,
    require_timeouts,
)
from training.day04.config import concerts_dsn
from training.day04.holds import HoldState

log = logging.getLogger(__name__)

NO_SUCH_CHARGE: Final = {"detail": "no charge with that key"}

FIND_OPEN: Final = """
SELECT hold_id, request_id
  FROM reconciliations
 WHERE resolved_at IS NULL
 ORDER BY opened_at, hold_id
"""

FIND_OPEN_LONGER_THAN: Final = """
SELECT hold_id, request_id, reason, opened_at
  FROM reconciliations
 WHERE resolved_at IS NULL
   AND opened_at < clock_timestamp() - %s
 ORDER BY opened_at, hold_id
"""

LOOK_AT_DOUBT: Final = """
SELECT p.amount_minor, p.charge_id, clock_timestamp() - h.payment_started_at
  FROM holds AS h
  LEFT JOIN payments AS p USING (hold_id)
 WHERE h.hold_id = %s
   AND h.state = 'in_doubt'
"""

FIND_STATE: Final = "SELECT state FROM holds WHERE hold_id = %s"

FIND_CHARGE: Final = "SELECT charge_id FROM payments WHERE hold_id = %s"

STORE_CHARGE: Final = """
UPDATE payments SET charge_id = %s WHERE hold_id = %s AND charge_id IS NULL RETURNING hold_id
"""

CONFIRM: Final = """
WITH doubt AS (
    SELECT hold_id
      FROM holds
     WHERE hold_id = %(hold_id)s
       AND state = 'in_doubt'
       FOR UPDATE SKIP LOCKED
), settled AS (
    UPDATE holds AS h
       SET state = 'confirmed', resolved_at = clock_timestamp()
      FROM doubt
     WHERE h.hold_id = doubt.hold_id
    RETURNING h.hold_id
), closed AS (
    UPDATE reconciliations AS r
       SET resolved_at = clock_timestamp(), resolution = 'confirmed', evidence = %(evidence)s
      FROM settled
     WHERE r.hold_id = settled.hold_id
       AND r.resolved_at IS NULL
)
SELECT hold_id FROM settled
"""

RELEASE: Final = """
WITH doubt AS (
    SELECT hold_id
      FROM holds
     WHERE hold_id = %(hold_id)s
       AND state = 'in_doubt'
       FOR UPDATE SKIP LOCKED
), unpaid AS (
    SELECT p.hold_id
      FROM payments AS p
      JOIN doubt USING (hold_id)
     WHERE p.charge_id IS NULL
       FOR UPDATE OF p
), settled AS (
    UPDATE holds AS h
       SET state = 'released', resolved_at = clock_timestamp(), evidence = %(evidence)s
      FROM unpaid
     WHERE h.hold_id = unpaid.hold_id
    RETURNING h.hold_id
), closed AS (
    UPDATE reconciliations AS r
       SET resolved_at = clock_timestamp(), resolution = 'released', evidence = %(evidence)s
      FROM settled
     WHERE r.hold_id = settled.hold_id
       AND r.resolved_at IS NULL
)
SELECT hold_id FROM settled
"""


@dataclass(frozen=True, slots=True)
class Report:
    confirmed: int
    released: int
    still_in_doubt: int


@dataclass(frozen=True, slots=True)
class OpenReconciliation:
    hold_id: int
    request_id: str
    reason: str
    opened_at: datetime


def reconcile(
    dsn: str, paystub: httpx.Client, *, no_charge_after: timedelta = timedelta(seconds=60)
) -> Report:
    require_timeouts(paystub)
    if no_charge_after < timedelta(0):
        raise ValueError("no_charge_after must not be negative")
    found: Counter[HoldState | None] = Counter()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_isolation TO 'read committed'")
        conn.execute("SET lock_timeout TO '2s'")
        for hold_id, request_id in conn.execute(FIND_OPEN).fetchall():
            try:
                found[_look_into(conn, paystub, hold_id, request_id, no_charge_after)] += 1
            except psycopg.Error as error:
                if conn.closed:
                    raise
                log.error("the database refused to settle %s: %s", request_id, without_data(error))
                found["in_doubt"] += 1
    return Report(found["confirmed"], found["released"], found["in_doubt"])


def open_longer_than(conn: Conn, age: timedelta) -> list[OpenReconciliation]:
    if age < timedelta(0):
        raise ValueError("the age must not be negative")
    rows = conn.execute(FIND_OPEN_LONGER_THAN, (age,)).fetchall()
    return [OpenReconciliation(*row) for row in rows]


def _look_into(
    conn: Conn, paystub: httpx.Client, hold_id: int, request_id: str, no_charge_after: timedelta
) -> HoldState | None:
    doubt = conn.execute(LOOK_AT_DOUBT, (hold_id,)).fetchone()
    if doubt is None:
        return None
    amount_minor, charge_id, age = doubt
    if charge_id is not None:
        return _confirm(conn, hold_id, request_id, charge_id, f"charge {charge_id} was on record")
    if amount_minor is None or age is None:
        log.warning("%s stays in doubt: it has no payment on record", request_id)
        return "in_doubt"

    reply = look_up_charge(paystub, request_id)

    if charge_id := charge_id_in(reply, 200, amount_minor):
        if not _store_charge(conn, hold_id, request_id, charge_id):
            return "in_doubt"
        return _confirm(conn, hold_id, request_id, charge_id, f"PayStub has charge {charge_id}")
    if _has_no_such_charge(reply) and age > no_charge_after:
        return _release(conn, hold_id, request_id, age // timedelta(seconds=1))
    log.warning("%s stays in doubt: PayStub answered %s", request_id, _describe(reply))
    return "in_doubt"


def _store_charge(conn: Conn, hold_id: int, request_id: str, charge_id: str) -> bool:
    try:
        if conn.execute(STORE_CHARGE, (charge_id, hold_id)).fetchone() is not None:
            return True
        on_record = conn.execute(FIND_CHARGE, (hold_id,)).fetchone()
    except psycopg.Error as error:
        log.error(
            "charge %s for %s was found but not stored: %s",
            charge_id,
            request_id,
            without_data(error),
        )
        if conn.closed:
            raise
        return False
    if on_record == (charge_id,):
        return True
    log.error(
        "charge %s for %s was found, but on record is %s",
        charge_id,
        request_id,
        on_record[0] if on_record else "no payment",
    )
    return False


def _confirm(
    conn: Conn, hold_id: int, request_id: str, charge_id: str, evidence: str
) -> HoldState | None:
    if conn.execute(CONFIRM, {"hold_id": hold_id, "evidence": evidence}).fetchone() is not None:
        return "confirmed"
    state = _state_of(conn, hold_id)
    if state == "in_doubt":
        log.warning("%s is locked, but charge %s was made for it", request_id, charge_id)
        return "in_doubt"
    if state == "released":
        log.error("refund due: %s was released, but charge %s was made", request_id, charge_id)
    return None


def _release(conn: Conn, hold_id: int, request_id: str, age_s: int) -> HoldState | None:
    evidence = (
        f"PayStub answered 404 (no charge with that key) {age_s} seconds"
        " after the payment was started"
    )
    if conn.execute(RELEASE, {"hold_id": hold_id, "evidence": evidence}).fetchone() is not None:
        return "released"
    if _state_of(conn, hold_id) != "in_doubt":
        return None
    log.warning("%s stays in doubt: PayStub answered 404, but it is in use", request_id)
    return "in_doubt"


def _state_of(conn: Conn, hold_id: int) -> HoldState:
    row = conn.execute(FIND_STATE, (hold_id,)).fetchone()
    assert row is not None
    state: HoldState = row[0]
    return state


def _has_no_such_charge(reply: Reply) -> bool:
    if isinstance(reply, httpx.RequestError) or reply.status_code != 404:
        return False
    try:
        return bool(reply.json() == NO_SUCH_CHARGE)
    except ValueError:
        return False


def _describe(reply: Reply) -> str:
    if isinstance(reply, httpx.Response) and reply.status_code == 200:
        try:
            charge = Charge.model_validate_json(reply.content)
        except ValidationError:
            return "200, but not with a charge"
        return f"200 with charge {charge.charge_id} for another amount or currency"
    return describe(reply)


def main() -> None:
    parser = argparse.ArgumentParser(description="Settle holds in doubt: one run.")
    parser.add_argument("--no-charge-after", type=float, default=60.0, metavar="SECONDS")
    parser.add_argument("--open-longer-than", type=float, metavar="SECONDS")
    options = parser.parse_args()
    if options.open_longer_than is not None:
        with psycopg.connect(concerts_dsn()) as conn:
            for one in open_longer_than(conn, timedelta(seconds=options.open_longer_than)):
                print(f"{one.opened_at:%Y-%m-%d %H:%M:%S%z}  {one.request_id}: {one.reason}")
        return
    with paystub_client() as paystub:
        waiting_time = timedelta(seconds=options.no_charge_after)
        report = reconcile(concerts_dsn(), paystub, no_charge_after=waiting_time)
    print(
        f"confirmed {report.confirmed}, released {report.released},"
        f" still in doubt {report.still_in_doubt}"
    )


if __name__ == "__main__":
    main()
