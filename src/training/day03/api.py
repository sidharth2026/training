"""A3.2 and A3.3 · What both order endpoints share: tokens, keys, orders and refusals."""

import json
import re
from collections.abc import Mapping
from typing import Annotated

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


def claim_order(conn: Conn, client_id: str, key: str, order: NewOrder) -> Replay | None:
    match claim_key(conn, client_id, key, hash_request(order.model_dump())):
        case Fresh():
            return None
        case Replay() as answer:
            return answer
        case Mismatch():
            raise Refusal(422, "IDEMPOTENCY_KEY_REUSED", "same key, different order")
        case InProgress():
            raise Refusal(409, "REQUEST_IN_PROGRESS", "retry shortly")


async def _authenticated_client(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> str:
    clients: Mapping[str, str] = request.app.state.clients
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or token not in clients:
        raise Refusal(401, "UNAUTHENTICATED", "a known bearer token is required")
    return clients[token]


async def _valid_key(idempotency_key: Annotated[str | None, Header()] = None) -> str:
    if idempotency_key is None:
        raise Refusal(400, "IDEMPOTENCY_KEY_MISSING", "send an Idempotency-Key header")
    if not _VALID_KEY.fullmatch(idempotency_key):
        raise Refusal(400, "IDEMPOTENCY_KEY_INVALID", "a key is 1 to 200 visible ASCII characters")
    return idempotency_key


ClientId = Annotated[str, Depends(_authenticated_client)]
IdempotencyKey = Annotated[str, Depends(_valid_key)]


def bookshop_api(clients: Mapping[str, str]) -> FastAPI:
    app = FastAPI(title="Bookshop orders")
    app.state.clients = clients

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

    return app
