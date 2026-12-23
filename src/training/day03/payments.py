"""A3.3 · Charging through PayStub, and what each of its replies proves."""

import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import quote, unquote

import httpx
from pydantic import BaseModel, Field, ValidationError

from training.day03.retries import call_with_retries

CURRENCY = "INR"
MAX_ATTEMPTS = 3
DEADLINE_S = 5.0

_WORTH_ANOTHER_ATTEMPT = frozenset({502, 503, 504})
_CHARGE_MAY_STILL_ARRIVE = frozenset({201, 502, 504})


@dataclass(frozen=True, slots=True)
class Paid:
    charge_id: str


@dataclass(frozen=True, slots=True)
class NotPaid:
    pass


@dataclass(frozen=True, slots=True)
class Unknown:
    reason: str


type Outcome = Paid | NotPaid | Unknown
type Reply = httpx.Response | httpx.RequestError


class Charge(BaseModel):
    charge_id: Annotated[str, Field(min_length=1)]
    amount_minor: int
    currency: str


class _Unconfirmed(Exception):
    def __init__(self, *, retryable: bool) -> None:
        super().__init__("PayStub did not confirm the charge")
        self.retryable = retryable


def payment_key(client_id: str, key: str) -> str:
    return f"{quote(client_id, safe='')}:{quote(key, safe='')}"


def split_payment_key(payment_key: str) -> tuple[str, str]:
    client_id, _, key = payment_key.partition(":")
    return unquote(client_id), unquote(key)


def require_timeouts(paystub: httpx.Client) -> None:
    if None in paystub.timeout.as_dict().values():
        raise ValueError("the PayStub client needs a connect, read, write and pool timeout")


def look_up_charge(paystub: httpx.Client, payment_key: str) -> Reply:
    try:
        return paystub.get(f"/charges/{quote(payment_key, safe='')}")
    except httpx.RequestError as error:
        return error


class Payments:
    def __init__(
        self,
        paystub: httpx.Client,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        require_timeouts(paystub)
        self._paystub = paystub
        self._clock = clock
        self._sleep = sleep

    def pay(self, key: str, amount_minor: int) -> Outcome:
        doubts: list[str] = []

        def attempt() -> Paid:
            charged = self._charge(key, amount_minor)
            if charge_id := charge_id_in(charged, 201, amount_minor):
                return Paid(charge_id)
            found = look_up_charge(self._paystub, key)
            if charge_id := charge_id_in(found, 200, amount_minor):
                return Paid(charge_id)
            if not _proves_no_charge(charged, found):
                doubts.append(f"charge: {describe(charged)}, lookup: {describe(found)}")
            raise _Unconfirmed(retryable=_is_temporary(charged))

        try:
            return call_with_retries(
                attempt,
                is_retryable=lambda error: isinstance(error, _Unconfirmed) and error.retryable,
                max_attempts=MAX_ATTEMPTS,
                deadline_s=DEADLINE_S,
                clock=self._clock,
                sleep=self._sleep,
                rng=random.Random(),
            )
        except _Unconfirmed:
            return Unknown("; ".join(doubts)) if doubts else NotPaid()

    def _charge(self, key: str, amount_minor: int) -> Reply:
        try:
            return self._paystub.post(
                "/charges",
                headers={"Idempotency-Key": key},
                json={"amount_minor": amount_minor, "currency": CURRENCY},
            )
        except httpx.RequestError as error:
            return error


def charge_id_in(reply: Reply, expected_status: int, amount_minor: int) -> str | None:
    if isinstance(reply, httpx.RequestError) or reply.status_code != expected_status:
        return None
    try:
        charge = Charge.model_validate_json(reply.content)
    except ValidationError:
        return None
    if (charge.amount_minor, charge.currency) != (amount_minor, CURRENCY):
        return None
    return charge.charge_id


def has_no_charge(found: Reply) -> bool:
    return isinstance(found, httpx.Response) and found.status_code == 404


def _proves_no_charge(charged: Reply, found: Reply) -> bool:
    return (
        isinstance(charged, httpx.Response)
        and charged.status_code not in _CHARGE_MAY_STILL_ARRIVE
        and has_no_charge(found)
    )


def _is_temporary(charged: Reply) -> bool:
    if isinstance(charged, httpx.Response):
        return charged.status_code in _WORTH_ANOTHER_ATTEMPT
    return isinstance(charged, httpx.TransportError)


def describe(reply: Reply) -> str:
    if isinstance(reply, httpx.Response):
        return str(reply.status_code)
    return type(reply).__name__
