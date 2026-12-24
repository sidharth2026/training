"""An in-memory book of holds against a fixed capacity."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from training.day01.clock import Clock


class HoldState(Enum):
    HELD = "held"
    CONFIRMED = "confirmed"
    RELEASED = "released"
    IN_DOUBT = "in_doubt"


COUNTED = frozenset({HoldState.HELD, HoldState.CONFIRMED, HoldState.IN_DOUBT})


class InsufficientCapacity(Exception):
    pass


class RequestMismatch(Exception):
    pass


class IllegalTransition(Exception):
    pass


@dataclass(slots=True)
class Hold:
    request_id: str
    quantity: int
    state: HoldState
    expires_at: datetime
    payment_started: bool = False


class HoldBook:
    def __init__(self, capacity: int, lease: timedelta, clock: Clock) -> None:
        if capacity < 0:
            raise ValueError("capacity cannot be negative")
        self._capacity = capacity
        self._lease = lease
        self._clock = clock
        self._holds: dict[str, Hold] = {}

    def counted(self) -> int:
        """Units that are not available: held, confirmed, or in doubt."""
        return sum(h.quantity for h in self._holds.values() if h.state in COUNTED)

    def get(self, request_id: str) -> Hold:
        return self._holds[request_id]

    def reserve(self, request_id: str, quantity: int) -> Hold:
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        existing = self._holds.get(request_id)
        if existing is not None:
            if existing.quantity != quantity:
                raise RequestMismatch(request_id)
            return existing  # a retry of the same request gets the same hold
        if self.counted() + quantity > self._capacity:
            raise InsufficientCapacity(request_id)
        hold = Hold(request_id, quantity, HoldState.HELD, self._clock.now() + self._lease)
        self._holds[request_id] = hold
        return hold

    def start_payment(self, request_id: str) -> None:
        hold = self._holds[request_id]
        if hold.state is not HoldState.HELD:
            raise IllegalTransition(f"{request_id}: cannot pay from {hold.state.value}")
        if hold.expires_at <= self._clock.now():
            raise IllegalTransition(f"{request_id}: the lease has expired")
        hold.payment_started = True

    def confirm(self, request_id: str) -> None:
        hold = self._holds[request_id]
        if hold.state is HoldState.CONFIRMED:
            return
        if hold.state is HoldState.RELEASED:
            raise IllegalTransition(f"{request_id}: released holds cannot be confirmed")
        hold.state = HoldState.CONFIRMED

    def release(self, request_id: str) -> None:
        hold = self._holds[request_id]
        if hold.state is HoldState.RELEASED:
            return
        if hold.state is HoldState.CONFIRMED:
            raise IllegalTransition(f"{request_id}: confirmed holds cannot be released")
        hold.state = HoldState.RELEASED

    def sweep(self) -> list[str]:
        """Expire overdue holds. Release only when no payment was ever started."""
        now = self._clock.now()
        touched: list[str] = []
        for hold in self._holds.values():
            if hold.state is HoldState.HELD and hold.expires_at <= now:
                hold.state = HoldState.IN_DOUBT if hold.payment_started else HoldState.RELEASED
                touched.append(hold.request_id)
        return touched
