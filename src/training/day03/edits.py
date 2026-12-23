"""A3.5 · Reading an order, and changing its address without overwriting a newer change."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, Header, Path
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from training.day02.transactions import Conn
from training.day03.api import ClientId, Refusal

_ONE_STRONG_TAG = re.compile(r'"([\x21\x23-\x7e\x80-\xff]*)"')


def _readable(address: str) -> str:
    if not address.strip():
        raise ValueError("an address cannot be blank")
    if any(unicodedata.category(char) == "Cc" and char != "\n" for char in address):
        raise ValueError("an address cannot contain control characters")
    return address


class AddressChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    address: Annotated[str, Field(min_length=1, max_length=500), AfterValidator(_readable)]


async def _expected_version(if_match: Annotated[list[str] | None, Header()] = None) -> str:
    if not if_match:
        raise Refusal(428, "IF_MATCH_REQUIRED", "send the order's ETag in an If-Match header")
    tag = _ONE_STRONG_TAG.fullmatch(if_match[0])
    if len(if_match) > 1 or tag is None:
        raise Refusal(400, "IF_MATCH_INVALID", "If-Match must be the one ETag you read")
    return tag[1]


OrderId = Annotated[int, Path(ge=1, le=2**63 - 1)]
ExpectedVersion = Annotated[str, Depends(_expected_version)]


@dataclass(frozen=True, slots=True)
class OrderView:
    order_id: int
    book_id: str
    quantity: int
    address: str | None
    status: str
    version: int

    def reply(self) -> JSONResponse:
        body = {
            "order_id": self.order_id,
            "book_id": self.book_id,
            "quantity": self.quantity,
            "address": self.address,
            "status": self.status,
        }
        return JSONResponse(body, headers={"ETag": f'"{self.version}"'})


def read_order(conn: Conn, client_id: str, order_id: int) -> OrderView:
    row = conn.execute(
        "SELECT order_id, book_id, quantity, address, status, version FROM orders"
        " WHERE order_id = %s AND client_id = %s",
        (order_id, client_id),
    ).fetchone()
    if row is None:
        raise Refusal(404, "ORDER_NOT_FOUND", "no such order")
    return OrderView(*row)


def change_address(
    conn: Conn, client_id: str, order_id: int, expected_version: str, address: str
) -> OrderView:
    row = conn.execute(
        "UPDATE orders SET address = %s, version = version + 1"
        " WHERE order_id = %s AND client_id = %s AND version::text = %s"
        " RETURNING order_id, book_id, quantity, address, status, version",
        (address, order_id, client_id, expected_version),
    ).fetchone()
    if row is None:
        read_order(conn, client_id, order_id)
        raise Refusal(412, "VERSION_MISMATCH", "the order has changed: read it again")
    return OrderView(*row)


def add_order_routes(app: FastAPI, dsn: str) -> None:
    @app.get("/orders/{order_id}")
    def get_order(client_id: ClientId, order_id: OrderId) -> JSONResponse:
        with psycopg.connect(dsn) as conn:
            return read_order(conn, client_id, order_id).reply()

    @app.patch("/orders/{order_id}")
    def patch_order(
        client_id: ClientId,
        expected_version: ExpectedVersion,
        order_id: OrderId,
        change: AddressChange,
    ) -> JSONResponse:
        with psycopg.connect(dsn) as conn:
            changed = change_address(conn, client_id, order_id, expected_version, change.address)
        return changed.reply()
