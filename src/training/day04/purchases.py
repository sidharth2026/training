"""A4.2 · Buying tickets: hold them, charge for them, then confirm or release."""

import logging
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Final

import psycopg

from training.day02.transactions import Conn
from training.day03.errors import without_data
from training.day03.payments import NotPaid, Outcome, Paid, Payments, Unknown
from training.day04.holds import (
    Hold,
    IllegalTransition,
    PaymentAlreadyStarted,
    confirm,
    release,
    reserve,
    start_payment,
)

log = logging.getLogger(__name__)

NOT_CHARGED: Final = "PayStub refused every attempt and has no charge for this key"

STORE_AMOUNT: Final = """
INSERT INTO payments (hold_id, amount_minor) VALUES (%s, %s) ON CONFLICT (hold_id) DO NOTHING
"""

FIND_PAYMENT: Final = "SELECT amount_minor, charge_id FROM payments WHERE hold_id = %s"

STORE_CHARGE: Final = "UPDATE payments SET charge_id = %s WHERE hold_id = %s RETURNING hold_id"

FIND_STATE: Final = "SELECT state FROM holds WHERE hold_id = %s"


class UnknownEvent(Exception):
    pass


@dataclass(frozen=True, slots=True)
class TicketSales:
    dsn: str
    payments: Payments
    ticket_price_minor: int
    lease: timedelta

    def buy(self, event_id: int, request_id: str, quantity: int) -> Hold:
        with self._connect() as conn:
            try:
                hold = reserve(conn, event_id, request_id, quantity, self.lease)
            except LookupError as exc:
                raise UnknownEvent(event_id) from exc
            amount_minor = self._start(conn, hold)
            if amount_minor is None:
                return _as_it_is_now(conn, hold)

        outcome = self.payments.pay(request_id, amount_minor)

        if isinstance(outcome, Paid):
            self._store_charge(hold, outcome.charge_id)
        elif isinstance(outcome, Unknown):
            log.warning("the payment of %s has no known outcome: %s", request_id, outcome.reason)
        with self._connect() as conn:
            _settle(conn, request_id, outcome)
            return _as_it_is_now(conn, hold)

    def _connect(self) -> Conn:
        return psycopg.connect(self.dsn, autocommit=True)

    def _start(self, conn: Conn, hold: Hold) -> int | None:
        if hold.state in ("confirmed", "released"):
            return None
        _, charge_id = _find_payment(conn, hold)
        if charge_id is not None:
            _confirm(conn, hold.request_id, charge_id)
            return None
        if hold.state == "in_doubt":
            return None
        conn.execute(STORE_AMOUNT, (hold.hold_id, self.ticket_price_minor * hold.quantity))
        amount_minor, _ = _find_payment(conn, hold)
        try:
            start_payment(conn, hold.request_id)
        except PaymentAlreadyStarted:
            return None
        except IllegalTransition:
            with suppress(IllegalTransition):
                release(conn, hold.request_id)
            return None
        return amount_minor

    def _store_charge(self, hold: Hold, charge_id: str) -> None:
        try:
            with self._connect() as conn:
                if conn.execute(STORE_CHARGE, (charge_id, hold.hold_id)).fetchone() is None:
                    raise LookupError(f"no payment for {hold.request_id}")
        except Exception as error:
            log.error(
                "charge %s for %s was made but not stored: %s",
                charge_id,
                hold.request_id,
                without_data(error),
            )
            raise


def _find_payment(conn: Conn, hold: Hold) -> tuple[int | None, str | None]:
    row = conn.execute(FIND_PAYMENT, (hold.hold_id,)).fetchone()
    return (None, None) if row is None else (row[0], row[1])


def _settle(conn: Conn, request_id: str, outcome: Outcome) -> None:
    match outcome:
        case Paid(charge_id):
            _confirm(conn, request_id, charge_id)
        case NotPaid():
            with suppress(IllegalTransition):
                release(conn, request_id, evidence=NOT_CHARGED)


def _confirm(conn: Conn, request_id: str, charge_id: str) -> None:
    try:
        confirm(conn, request_id)
    except IllegalTransition:
        log.error("refund due: %s was released, but charge %s was made", request_id, charge_id)


def _as_it_is_now(conn: Conn, hold: Hold) -> Hold:
    row = conn.execute(FIND_STATE, (hold.hold_id,)).fetchone()
    assert row is not None
    return replace(hold, state=row[0])
