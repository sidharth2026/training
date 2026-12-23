"""A3.2 · Placing an order once, however many times the request arrives."""

import json
import re
from collections.abc import Mapping
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from training.day02.transactions import Conn
from training.day03.idempotency import (
    Fresh,
    InProgress,
    Mismatch,
    Replay,
    claim_key,
    hash_request,
    store_answer,
)

_VALID_KEY = re.compile(r"[\x21-\x7e]{1,200}")


class NewOrder(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    book_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]
    quantity: Annotated[int, Field(ge=1, le=1000)]


class Refusal(Exception):
    def __init__(self, status_code: int, code: str, detail: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail


def place_order(conn: Conn, client_id: str, key: str, order: NewOrder) -> Replay:
    with conn.transaction():
        match claim_key(conn, client_id, key, hash_request(order.model_dump())):
            case Replay() as answer:
                return answer
            case Mismatch():
                raise Refusal(422, "IDEMPOTENCY_KEY_REUSED", "same key, different order")
            case InProgress():
                raise Refusal(409, "REQUEST_IN_PROGRESS", "retry shortly")
            case Fresh():
                row = conn.execute(
                    "INSERT INTO orders (client_id, book_id, quantity) VALUES (%s, %s, %s)"
                    " RETURNING order_id",
                    (client_id, order.book_id, order.quantity),
                ).fetchone()
                assert row is not None
                body = {"order_id": row[0], "status": "placed"}
                return store_answer(conn, client_id, key, 201, body)


def create_app(dsn: str, clients: Mapping[str, str]) -> FastAPI:
    app = FastAPI(title="Bookshop orders")

    async def authenticated_client(authorization: Annotated[str | None, Header()] = None) -> str:
        scheme, _, token = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or token not in clients:
            raise Refusal(401, "UNAUTHENTICATED", "a known bearer token is required")
        return clients[token]

    async def valid_key(idempotency_key: Annotated[str | None, Header()] = None) -> str:
        if idempotency_key is None:
            raise Refusal(400, "IDEMPOTENCY_KEY_MISSING", "send an Idempotency-Key header")
        if not _VALID_KEY.fullmatch(idempotency_key):
            raise Refusal(
                400, "IDEMPOTENCY_KEY_INVALID", "a key is 1 to 200 visible ASCII characters"
            )
        return idempotency_key

    @app.exception_handler(Refusal)
    async def refuse(_: Request, refusal: Refusal) -> JSONResponse:
        headers = {"WWW-Authenticate": "Bearer"} if refusal.status_code == 401 else None
        body = {"code": refusal.code, "detail": refusal.detail}
        return JSONResponse(body, refusal.status_code, headers)

    @app.exception_handler(RequestValidationError)
    async def refuse_invalid_order(_: Request, invalid: RequestValidationError) -> Response:
        detail = [
            {name: error[name] for name in ("type", "loc", "msg")} for error in invalid.errors()
        ]
        return Response(json.dumps({"detail": detail}), 422, media_type="application/json")

    @app.post("/orders", status_code=201)
    def post_orders(
        client_id: Annotated[str, Depends(authenticated_client)],
        key: Annotated[str, Depends(valid_key)],
        order: NewOrder,
    ) -> JSONResponse:
        with psycopg.connect(dsn) as conn:
            answer = place_order(conn, client_id, key, order)
        return JSONResponse(answer.body, answer.status_code)

    return app
