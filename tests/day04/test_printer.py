"""A4.6: a ticket printer that fences off workers that were away for too long."""

import sys
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.day04.test_holds import LEASE, add_event, hold_row
from tests.day04.test_purchases import END_LEASE
from training.day02.transactions import Conn
from training.day04 import holds
from training.day04.holds import IllegalTransition, confirm, reserve, start_payment
from training.day04.printer import StaleToken, Ticket, TicketPrinter
from training.day04.sweeper import sweep

CHECKS = """
   AND state = 'held'
   AND payment_started_at IS NULL
   AND expires_at > clock_timestamp()
"""


class Sale:
    def __init__(self, conn: Conn, printer: TicketPrinter, event_id: int) -> None:
        self.conn = conn
        self.printer = printer
        self.event_id = event_id
        self.charged: list[str] = []

    def worker(self, buyer: str) -> Iterator[int]:
        hold = reserve(self.conn, self.event_id, buyer, 1, LEASE)
        yield hold.hold_id
        start_payment(self.conn, buyer)
        self.charged.append(buyer)
        self.printer.print_ticket(self.event_id, hold.hold_id, buyer)
        confirm(self.conn, buyer)

    def end_the_lease_of(self, buyer: str) -> None:
        self.conn.execute(END_LEASE, (buyer,))
        assert [swept.state for swept in sweep(self.conn)] == ["released"]


def finish(worker: Iterator[int]) -> None:
    assert next(worker, None) is None


@pytest.fixture
def printer() -> TicketPrinter:
    return TicketPrinter()


@pytest.fixture
def unchecked_start_payment(monkeypatch: pytest.MonkeyPatch) -> None:
    assert CHECKS in holds.START_PAYMENT
    monkeypatch.setattr(holds, "START_PAYMENT", holds.START_PAYMENT.replace(CHECKS, "\n"))


@pytest.mark.usefixtures("unchecked_start_payment")
def test_a_worker_that_was_frozen_past_its_lease_is_refused_by_the_printer(
    observer: Conn, printer: TicketPrinter
) -> None:
    sale = Sale(observer, printer, add_event(observer, 1))
    frozen = sale.worker("buyer 1")
    first_token = next(frozen)
    sale.end_the_lease_of("buyer 1")
    second = sale.worker("buyer 2")
    second_token = next(second)
    finish(second)

    with pytest.raises(StaleToken):
        next(frozen)

    assert first_token < second_token
    assert printer.printed == [Ticket(sale.event_id, second_token, "buyer 2")]
    assert hold_row(observer, "buyer 1")["state"] == "released"
    assert hold_row(observer, "buyer 2")["state"] == "confirmed"
    assert sale.charged == ["buyer 2", "buyer 1"]


def test_the_check_in_start_payment_stops_the_same_worker_before_any_money_moves(
    observer: Conn, printer: TicketPrinter
) -> None:
    sale = Sale(observer, printer, add_event(observer, 1))
    frozen = sale.worker("buyer 1")
    next(frozen)
    sale.end_the_lease_of("buyer 1")
    second = sale.worker("buyer 2")
    next(second)
    finish(second)

    with pytest.raises(IllegalTransition):
        next(frozen)

    assert [ticket.holder for ticket in printer.printed] == ["buyer 2"]
    assert sale.charged == ["buyer 2"]


@pytest.mark.demonstration
@pytest.mark.usefixtures("unchecked_start_payment")
def test_a_stale_worker_that_comes_before_the_new_token_still_gets_its_ticket(
    observer: Conn, printer: TicketPrinter
) -> None:
    sale = Sale(observer, printer, add_event(observer, 1))
    frozen = sale.worker("buyer 1")
    next(frozen)
    sale.end_the_lease_of("buyer 1")
    second = sale.worker("buyer 2")
    next(second)

    with pytest.raises(IllegalTransition):
        next(frozen)
    finish(second)

    assert [ticket.holder for ticket in printer.printed] == ["buyer 1", "buyer 2"]


@pytest.mark.demonstration
def test_with_two_seats_the_slower_of_two_paying_buyers_gets_no_ticket(
    observer: Conn, printer: TicketPrinter
) -> None:
    sale = Sale(observer, printer, add_event(observer, 2))
    slow, fast = sale.worker("slow"), sale.worker("fast")
    next(slow)
    next(fast)
    finish(fast)

    with pytest.raises(StaleToken):
        next(slow)

    assert sale.charged == ["fast", "slow"]
    assert [ticket.holder for ticket in printer.printed] == ["fast"]


@given(st.lists(st.tuples(st.integers(1, 3), st.integers(1, 9))))
def test_only_a_token_above_all_earlier_ones_of_its_event_is_printed(
    requests: list[tuple[int, int]],
) -> None:
    printer = TicketPrinter()
    expected: list[Ticket] = []
    for event_id, token in requests:
        seen = [ticket.token for ticket in expected if ticket.event_id == event_id]
        if all(token > earlier for earlier in seen):
            expected.append(printer.print_ticket(event_id, token, "somebody"))
        else:
            with pytest.raises(StaleToken):
                printer.print_ticket(event_id, token, "somebody")

    assert printer.printed == expected


def test_workers_at_the_same_instant_are_printed_in_rising_order(printer: TicketPrinter) -> None:
    together = threading.Barrier(8, timeout=10)

    def ask(worker: int) -> None:
        together.wait()
        for token in range(worker, 2000, 8):
            try:
                printer.print_ticket(1, token, f"worker {worker}")
            except StaleToken:
                continue

    usual = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(ask, range(8)))
    finally:
        sys.setswitchinterval(usual)

    tokens = [ticket.token for ticket in printer.printed]
    assert tokens == sorted(set(tokens))
    assert tokens[-1] == 1999
