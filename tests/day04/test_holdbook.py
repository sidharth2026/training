from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hypothesis import strategies as st
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule

from training.day01.clock import FakeClock
from training.day04.holdbook import (
    HoldBook,
    HoldState,
    IllegalTransition,
    InsufficientCapacity,
    RequestMismatch,
)

CAPACITY = 10


class HoldBookMachine(RuleBasedStateMachine):
    """Hypothesis invents sequences of operations; the invariants must hold after every step."""

    requests = Bundle("requests")

    def __init__(self) -> None:
        super().__init__()
        self.clock = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
        self.book = HoldBook(CAPACITY, timedelta(minutes=5), self.clock)
        self.accepted: set[str] = set()
        self.paying: set[str] = set()
        self.released_on_request: set[str] = set()
        self.confirmed: set[str] = set()

    @rule(target=requests, request_id=st.sampled_from("abcdef"), quantity=st.integers(1, 6))
    def reserve(self, request_id: str, quantity: int) -> str:
        try:
            self.book.reserve(request_id, quantity)
            self.accepted.add(request_id)
        except (InsufficientCapacity, RequestMismatch):
            pass
        return request_id

    @rule(request_id=requests)
    def start_payment(self, request_id: str) -> None:
        try:
            self.book.start_payment(request_id)
            self.paying.add(request_id)
        except (KeyError, IllegalTransition):
            pass

    @rule(request_id=requests)
    def confirm(self, request_id: str) -> None:
        try:
            self.book.confirm(request_id)
            self.confirmed.add(request_id)
        except (KeyError, IllegalTransition):
            pass

    @rule(request_id=requests)
    def release(self, request_id: str) -> None:
        try:
            self.book.release(request_id)
            self.released_on_request.add(request_id)
        except (KeyError, IllegalTransition):
            pass

    @rule(minutes=st.integers(0, 10))
    def time_passes(self, minutes: int) -> None:
        self.clock.advance(timedelta(minutes=minutes))
        self.book.sweep()

    @invariant()
    def never_more_than_capacity(self) -> None:
        # Computed here, not by the book: everything that is not released counts.
        not_released = sum(
            self.book.get(r).quantity
            for r in self.accepted
            if self.book.get(r).state is not HoldState.RELEASED
        )
        assert not_released <= CAPACITY

    @invariant()
    def confirmed_stays_confirmed(self) -> None:
        for request_id in self.confirmed:
            assert self.book.get(request_id).state is HoldState.CONFIRMED

    @invariant()
    def time_alone_never_releases_a_started_payment(self) -> None:
        for request_id in self.paying - self.released_on_request:
            assert self.book.get(request_id).state is not HoldState.RELEASED


TestHoldBook = HoldBookMachine.TestCase
