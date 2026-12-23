"""A3.3 · Placing an order and paying for it, in three steps."""

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

import httpx
import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from training.day02.transactions import Conn
from training.day03.api import (
    ClientId,
    IdempotencyKey,
    NewOrder,
    Refusal,
    bookshop_api,
    claim_order,
)
from training.day03.edits import add_order_routes
from training.day03.idempotency import Replay, store_answer, stored_answer
from training.day03.outbox import add_order_placed
from training.day03.payments import NotPaid, Outcome, Paid, Payments, Unknown, payment_key

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PendingOrder:
    order_id: int
    payment_key: str
    amount_minor: int


def open_order(
    conn: Conn, client_id: str, key: str, order: NewOrder, prices: Mapping[str, int]
) -> PendingOrder | Replay:
    with conn.transaction():
        if answer := claim_order(conn, client_id, key, order):
            return answer
        if order.book_id not in prices:
            raise Refusal(422, "UNKNOWN_BOOK", "no such book")
        charge_key = payment_key(client_id, key)
        amount_minor = prices[order.book_id] * order.quantity
        row = conn.execute(
            "INSERT INTO orders (client_id, book_id, quantity, status, payment_key, amount_minor)"
            " VALUES (%s, %s, %s, 'payment_pending', %s, %s) RETURNING order_id",
            (client_id, order.book_id, order.quantity, charge_key, amount_minor),
        ).fetchone()
        assert row is not None
        return PendingOrder(row[0], charge_key, amount_minor)


def settle_order(
    conn: Conn, client_id: str, key: str, order_id: int, outcome: Outcome, *, was: str
) -> Replay | None:
    charge_id: str | None = None
    match outcome:
        case Paid(charge_id):
            status_code, status = 201, "paid"
        case NotPaid():
            status_code, status = 402, "payment_failed"
        case Unknown():
            status_code, status = 202, "payment_unknown"
    updated = conn.execute(
        "UPDATE orders SET status = %s, charge_id = %s, version = version + 1"
        " WHERE order_id = %s AND status = %s RETURNING book_id, quantity",
        (status, charge_id, order_id, was),
    ).fetchone()
    if updated is None:
        return None
    if isinstance(outcome, Paid):
        book_id, quantity = updated
        add_order_placed(conn, order_id, book_id, quantity)
    body = {"order_id": order_id, "status": status}
    return store_answer(conn, client_id, key, status_code, body)


def record_outcome(conn: Conn, client_id: str, key: str, order_id: int, outcome: Outcome) -> Replay:
    with conn.transaction():
        answer = settle_order(conn, client_id, key, order_id, outcome, was="payment_pending")
        if answer is None:
            return _taken_over(conn, client_id, key, order_id, outcome)
        if isinstance(outcome, Unknown):
            conn.execute(
                "INSERT INTO payment_reconciliations (order_id, reason) VALUES (%s, %s)",
                (order_id, outcome.reason),
            )
        return answer


def _taken_over(conn: Conn, client_id: str, key: str, order_id: int, outcome: Outcome) -> Replay:
    answer = stored_answer(conn, client_id, key)
    if isinstance(outcome, Paid) and answer.body["status"] == "payment_failed":
        log.error(
            "order %d was settled as not paid, but PayStub charged it: refund charge %s",
            order_id,
            outcome.charge_id,
        )
    return answer


def create_app(
    dsn: str,
    clients: Mapping[str, str],
    prices: Mapping[str, int],
    paystub: httpx.Client,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FastAPI:
    payments = Payments(paystub, clock=clock, sleep=sleep)
    app = bookshop_api(clients)
    add_order_routes(app, dsn)

    @app.post("/orders", status_code=201)
    def post_orders(client_id: ClientId, key: IdempotencyKey, order: NewOrder) -> JSONResponse:
        with psycopg.connect(dsn) as conn:
            opened = open_order(conn, client_id, key, order, prices)
        if isinstance(opened, Replay):
            return JSONResponse(opened.body, opened.status_code)

        outcome = payments.pay(opened.payment_key, opened.amount_minor)

        with psycopg.connect(dsn) as conn:
            answer = record_outcome(conn, client_id, key, opened.order_id, outcome)
        return JSONResponse(answer.body, answer.status_code)

    return app
