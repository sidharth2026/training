"""A4.2 · POST /events/{event_id}/purchases."""

import time
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Annotated, Final

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from training.day03.api import ClientId, IdempotencyKey, Refusal, bookshop_api
from training.day03.payments import Payments, payment_key
from training.day04.holds import HoldState, InsufficientCapacity, RequestMismatch
from training.day04.purchases import TicketSales, UnknownEvent

MAX_QUANTITY: Final = 100
MAX_PRICE_MINOR: Final = (2**63 - 1) // MAX_QUANTITY

STATUS_CODES: Final[Mapping[HoldState, int]] = {
    "confirmed": 201,
    "released": 402,
    "held": 202,
    "in_doubt": 202,
}


class NewPurchase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    quantity: Annotated[int, Field(ge=1, le=MAX_QUANTITY)]


def create_app(
    dsn: str,
    clients: Mapping[str, str],
    ticket_price_minor: int,
    paystub: httpx.Client,
    *,
    lease: timedelta = timedelta(minutes=5),
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FastAPI:
    if not 1 <= ticket_price_minor <= MAX_PRICE_MINOR:
        raise ValueError(f"the ticket price must be 1 to {MAX_PRICE_MINOR} paise")
    if lease <= timedelta(0):
        raise ValueError("the lease must be longer than zero")
    payments = Payments(paystub, clock=clock, sleep=sleep)
    sales = TicketSales(dsn, payments, ticket_price_minor, lease)
    app = bookshop_api(clients)
    app.title = "Concert tickets"

    @app.post("/events/{event_id}/purchases", status_code=201)
    def post_purchases(
        event_id: int, client_id: ClientId, key: IdempotencyKey, purchase: NewPurchase
    ) -> JSONResponse:
        request_id = f"tickets:{payment_key(client_id, key)}"
        try:
            hold = sales.buy(event_id, request_id, purchase.quantity)
        except UnknownEvent as exc:
            raise Refusal(404, "EVENT_NOT_FOUND", "no such event") from exc
        except InsufficientCapacity as exc:
            raise Refusal(409, "NOT_ENOUGH_TICKETS", "not enough tickets left") from exc
        except RequestMismatch as exc:
            raise Refusal(422, "IDEMPOTENCY_KEY_REUSED", "same key, different purchase") from exc
        body = {
            "hold_id": hold.hold_id,
            "request_id": hold.request_id,
            "quantity": hold.quantity,
            "state": hold.state,
        }
        return JSONResponse(body, STATUS_CODES[hold.state])

    return app
