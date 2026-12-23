"""A3.4 · Settling orders whose payment is unknown, one run at a time."""

import argparse
import logging
import uuid
from dataclasses import dataclass

import httpx
import psycopg

from training.day02.transactions import Conn
from training.day03.checkout import record_outcome, settle_order
from training.day03.payments import (
    NotPaid,
    Outcome,
    Paid,
    Reply,
    Unknown,
    charge_id_in,
    describe,
    has_no_charge,
    look_up_charge,
    require_timeouts,
    split_payment_key,
)
from training.day03.shop import bookshop_dsn, paystub_client

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Report:
    paid: int
    not_paid: int
    still_unknown: int


@dataclass(frozen=True, slots=True)
class Check:
    order_id: int
    claim_id: uuid.UUID
    payment_key: str
    amount_minor: int
    no_charge_counts: bool


def reconcile(
    dsn: str,
    paystub: httpx.Client,
    *,
    abandoned_after_s: float = 60.0,
    no_charge_after_s: float = 60.0,
    lease_s: float = 300.0,
    limit: int = 50,
) -> Report:
    require_timeouts(paystub)
    claim_id = uuid.uuid4()
    with psycopg.connect(dsn, autocommit=True) as conn:
        take_over_abandoned(conn, abandoned_after_s)
        claimed = claim_orders(conn, claim_id, lease_s, limit)

    paid = not_paid = still_unknown = 0
    for order_id in claimed:
        with psycopg.connect(dsn, autocommit=True) as conn:
            check = begin_check(conn, order_id, claim_id, lease_s, no_charge_after_s)
        if check is None:
            continue
        reply = look_up_charge(paystub, check.payment_key)
        outcome = judge(reply, check)
        with psycopg.connect(dsn, autocommit=True) as conn:
            recorded = record_check(conn, check, outcome, describe_evidence(reply, outcome))
        match recorded:
            case Paid():
                paid += 1
            case NotPaid():
                not_paid += 1
            case Unknown():
                still_unknown += 1
    return Report(paid, not_paid, still_unknown)


def take_over_abandoned(conn: Conn, abandoned_after_s: float) -> None:
    abandoned = conn.execute(
        "SELECT order_id FROM orders WHERE status = 'payment_pending'"
        " AND placed_at < now() - make_interval(secs => %s) ORDER BY order_id",
        (abandoned_after_s,),
    ).fetchall()
    for (order_id,) in abandoned:
        try:
            with conn.transaction():
                row = conn.execute(
                    "SELECT payment_key FROM orders"
                    " WHERE order_id = %s AND status = 'payment_pending' FOR UPDATE SKIP LOCKED",
                    (order_id,),
                ).fetchone()
                if row is not None:
                    client_id, key = split_payment_key(row[0])
                    reason = Unknown("the shop never recorded an outcome")
                    record_outcome(conn, client_id, key, order_id, reason)
        except psycopg.Error as error:
            log.error("could not take over order %d: %s", order_id, _without_row(error))


def claim_orders(conn: Conn, claim_id: uuid.UUID, lease_s: float, limit: int) -> list[int]:
    rows = conn.execute(
        "WITH due AS MATERIALIZED ("
        " SELECT order_id FROM payment_reconciliations"
        " WHERE settled_at IS NULL AND (claimed_until IS NULL OR claimed_until < now())"
        " ORDER BY checked_at NULLS FIRST, order_id LIMIT %s FOR UPDATE SKIP LOCKED)"
        " UPDATE payment_reconciliations AS r"
        " SET claim_id = %s, claimed_until = now() + make_interval(secs => %s)"
        " FROM due WHERE r.order_id = due.order_id RETURNING r.order_id",
        (limit, claim_id, lease_s),
    ).fetchall()
    return sorted(order_id for (order_id,) in rows)


def begin_check(
    conn: Conn, order_id: int, claim_id: uuid.UUID, lease_s: float, no_charge_after_s: float
) -> Check | None:
    row = conn.execute(
        "UPDATE payment_reconciliations AS r"
        " SET claimed_until = now() + make_interval(secs => %s), checked_at = now()"
        " FROM orders AS o"
        " WHERE r.order_id = %s AND r.claim_id = %s AND o.order_id = r.order_id"
        " RETURNING o.payment_key, o.amount_minor,"
        " r.opened_at < now() - make_interval(secs => %s)",
        (lease_s, order_id, claim_id, no_charge_after_s),
    ).fetchone()
    return None if row is None else Check(order_id, claim_id, *row)


def judge(reply: Reply, check: Check) -> Outcome:
    if charge_id := charge_id_in(reply, 200, check.amount_minor):
        return Paid(charge_id)
    if has_no_charge(reply) and check.no_charge_counts:
        return NotPaid()
    return Unknown(describe(reply))


def describe_evidence(reply: Reply, outcome: Outcome) -> str:
    match outcome:
        case Paid(charge_id):
            meaning = f"charge {charge_id}"
        case NotPaid():
            meaning = "no charge under this key"
        case Unknown() if has_no_charge(reply):
            meaning = "no charge under this key yet"
        case Unknown():
            meaning = "not an answer about this charge"
    return f"{describe(reply)}: {meaning}"


def record_check(conn: Conn, check: Check, outcome: Outcome, evidence: str) -> Outcome | None:
    settled = not isinstance(outcome, Unknown)
    try:
        with conn.transaction():
            still_mine = conn.execute(
                "UPDATE payment_reconciliations SET evidence = %s,"
                " claim_id = NULL, claimed_until = NULL,"
                " settled_at = CASE WHEN %s THEN now() END"
                " WHERE order_id = %s AND claim_id = %s RETURNING order_id",
                (evidence, settled, check.order_id, check.claim_id),
            ).fetchone()
            if still_mine is None:
                return None
            if settled:
                client_id, key = split_payment_key(check.payment_key)
                answer = settle_order(
                    conn, client_id, key, check.order_id, outcome, was="payment_unknown"
                )
                if answer is None:
                    raise RuntimeError(f"order {check.order_id} is not payment_unknown")
    except psycopg.Error as error:
        log.error("could not record order %d: %s", check.order_id, _without_row(error))
        return Unknown("not recorded")
    return outcome


def _without_row(error: psycopg.Error) -> str:
    return f"{type(error).__name__}: {error.diag.message_primary}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Settle orders whose payment is unknown: one run.")
    parser.add_argument("--abandoned-after", type=float, default=60.0, metavar="SECONDS")
    parser.add_argument("--no-charge-after", type=float, default=60.0, metavar="SECONDS")
    options = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    with paystub_client() as paystub:
        report = reconcile(
            bookshop_dsn(),
            paystub,
            abandoned_after_s=options.abandoned_after,
            no_charge_after_s=options.no_charge_after,
        )
    print(f"paid {report.paid}, not paid {report.not_paid}, unknown {report.still_unknown}")


if __name__ == "__main__":
    main()
