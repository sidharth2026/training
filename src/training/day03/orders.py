"""A3.2 · Placing an order once, however many times the request arrives."""

from collections.abc import Mapping

import psycopg
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from training.day02.transactions import Conn
from training.day03.api import ClientId, IdempotencyKey, NewOrder, bookshop_api, claim_order
from training.day03.idempotency import Replay, store_answer
from training.day03.outbox import add_order_placed


def place_order(conn: Conn, client_id: str, key: str, order: NewOrder) -> Replay:
    with conn.transaction():
        if answer := claim_order(conn, client_id, key, order):
            return answer
        row = conn.execute(
            "INSERT INTO orders (client_id, book_id, quantity) VALUES (%s, %s, %s)"
            " RETURNING order_id",
            (client_id, order.book_id, order.quantity),
        ).fetchone()
        assert row is not None
        add_order_placed(conn, row[0], order.book_id, order.quantity)
        body = {"order_id": row[0], "status": "placed"}
        return store_answer(conn, client_id, key, 201, body)


def create_app(dsn: str, clients: Mapping[str, str]) -> FastAPI:
    app = bookshop_api(clients)

    @app.post("/orders", status_code=201)
    def post_orders(client_id: ClientId, key: IdempotencyKey, order: NewOrder) -> JSONResponse:
        with psycopg.connect(dsn) as conn:
            answer = place_order(conn, client_id, key, order)
        return JSONResponse(answer.body, answer.status_code)

    return app
