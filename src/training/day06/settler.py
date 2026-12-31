"""A6.4 · Finish payments that were cut off: uv run python -m training.day06.settler"""

import argparse
import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

import httpx
import psycopg

from training.day02.transactions import Conn
from training.day03.config import paystub_client
from training.day03.errors import without_data
from training.day03.payments import (
    CURRENCY,
    Outcome,
    Paid,
    Payments,
    Unknown,
    describe,
    look_up_charge,
    require_timeouts,
)
from training.day05.canonical import NotCanonicalisable
from training.day06.approvals import (
    Claim,
    Result,
    charge_in,
    find_failed,
    has_late_charges,
    has_no_such_charge,
    record_outcome,
)
from training.day06.company import expenses_dsn

log = logging.getLogger(__name__)

LOCK_THE_JOB: Final = "SELECT pg_try_advisory_lock('approvals'::regclass::oid::bigint)"

FIND_OPEN: Final = """
SELECT approval_id, claim_id, spent_by, spent_at
  FROM approvals
 WHERE spent_at IS NOT NULL AND outcome IS NULL AND spent_at < clock_timestamp() - %s
 ORDER BY spent_at, approval_id
"""

LOOK_AT_PAYMENT: Final = """
SELECT p.request_hash, c.claim_id, c.claimant, c.amount_minor, c.currency, c.state
  FROM approvals AS p JOIN claims AS c USING (claim_id)
 WHERE p.approval_id = %s AND p.outcome IS NULL
"""

IS_OPEN: Final = "SELECT approval_id FROM approvals WHERE approval_id = %s AND outcome IS NULL"


@dataclass(frozen=True, slots=True)
class Report:
    paid: int
    not_paid: int
    still_paying: int


@dataclass(frozen=True, slots=True)
class OpenPayment:
    approval_id: str
    claim_id: str
    spent_by: str
    spent_at: datetime


class AlreadyRunning(Exception):
    pass


def settle(
    dsn: str,
    paystub: httpx.Client,
    *,
    after: timedelta = timedelta(seconds=60),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Report:
    require_timeouts(paystub)
    if after < timedelta(0):
        raise ValueError("after must not be negative")
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET lock_timeout TO '2s'")
        if conn.execute(LOCK_THE_JOB).fetchone() != (True,):
            raise AlreadyRunning("another settler is working on these payments")
        run = _Run(conn, paystub, Payments(paystub, clock=clock, sleep=sleep))
        results = Counter(run.settle(one.approval_id) for one in open_longer_than(conn, after))
    return Report(results["paid"], results["not_paid"], results["open"])


def open_longer_than(conn: Conn, age: timedelta) -> list[OpenPayment]:
    if age < timedelta(0):
        raise ValueError("the age must not be negative")
    return [OpenPayment(*row) for row in conn.execute(FIND_OPEN, (age,)).fetchall()]


@dataclass(frozen=True, slots=True)
class _Run:
    conn: Conn
    paystub: httpx.Client
    payments: Payments

    def settle(self, approval_id: str) -> Result | Literal["open"] | None:
        outcome: Outcome | None = None
        try:
            claim = self._claim_to_pay(approval_id)
            if claim is not None:
                outcome = self._find_out(approval_id, claim)
            if claim is not None and outcome is not None:
                payout = record_outcome(self.conn, claim.claim_id, approval_id, outcome)
                if payout.is_news:
                    return payout.outcome
                if payout.outcome is None and isinstance(outcome, Unknown):
                    log.warning("approval %s is still open: %s", approval_id, outcome.reason)
            return self._as_it_is_now(approval_id)
        except (psycopg.Error, LookupError) as error:
            log.error(
                "the payment of approval %s is not recorded, its charge is %s: %s",
                approval_id,
                outcome.charge_id if isinstance(outcome, Paid) else None,
                without_data(error),
            )
            if self.conn.closed:
                raise
            return self._as_it_is_now(approval_id)

    def _claim_to_pay(self, approval_id: str) -> Claim | None:
        row = self.conn.execute(LOOK_AT_PAYMENT, (approval_id,)).fetchone()
        if row is None:
            return None
        request_hash, *stored = row
        claim = Claim(*stored)
        try:
            if claim.state == "paying" and claim.request.hash == request_hash:
                return claim
        except NotCanonicalisable:
            pass
        log.error("approval %s is not paid: its claim is not what was approved", approval_id)
        return None

    def _find_out(self, approval_id: str, claim: Claim) -> Outcome | None:
        reply = look_up_charge(self.paystub, approval_id)
        charge = charge_in(reply)
        if charge is not None:
            if (charge.amount_minor, charge.currency) == (claim.amount_minor, CURRENCY):
                return Paid(charge.charge_id)
            log.error(
                "approval %s is still open: PayStub has charge %s for another amount or currency",
                approval_id,
                charge.charge_id,
            )
            return None
        if not has_no_such_charge(reply):
            log.warning(
                "approval %s is still open: PayStub answered %s", approval_id, describe(reply)
            )
            return None
        failed = find_failed(self.conn, claim.claim_id, approval_id)
        if has_late_charges(self.paystub, approval_id, failed):
            return None
        if self._as_it_is_now(approval_id) is None:
            return None
        return self.payments.pay(approval_id, claim.amount_minor)

    def _as_it_is_now(self, approval_id: str) -> Literal["open"] | None:
        is_open = self.conn.execute(IS_OPEN, (approval_id,)).fetchone() is not None
        return "open" if is_open else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Finish payments that were cut off: one run.")
    parser.add_argument("--after", type=float, default=60.0, metavar="SECONDS")
    parser.add_argument("--open-longer-than", type=float, metavar="SECONDS")
    options = parser.parse_args()
    if options.open_longer_than is not None:
        with psycopg.connect(expenses_dsn()) as conn:
            for one in open_longer_than(conn, timedelta(seconds=options.open_longer_than)):
                print(f"{one.spent_at:%Y-%m-%d %H:%M:%S%z}  {one.approval_id} for {one.claim_id}")
        return
    with paystub_client() as paystub:
        try:
            report = settle(expenses_dsn(), paystub, after=timedelta(seconds=options.after))
        except AlreadyRunning as error:
            raise SystemExit(str(error)) from None
    print(f"paid {report.paid}, not paid {report.not_paid}, still paying {report.still_paying}")


if __name__ == "__main__":
    main()
