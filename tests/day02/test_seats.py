"""A2.1 · The last seat, three ways. A2.2 · The same seat twice."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

import psycopg
import pytest

from tests.day02.racing import release_together
from training.day02 import seats, transactions
from training.day02.seats import Buy, SeatTaken, SoldOut
from training.day02.transactions import Conn

SEATS = 10
BUYERS = 50

CORRECT = [
    pytest.param(seats.buy_atomic, id="atomic"),
    pytest.param(seats.buy_locked, id="locked"),
    pytest.param(seats.buy_serializable, id="serializable"),
]
ALL = [pytest.param(seats.buy_naive, id="naive"), *CORRECT]


@dataclass(frozen=True)
class Outcome:
    """What a race left behind: what buyers were told, what the counter says, what rows exist."""

    successes: int
    sold_out: int
    seat_taken: int
    sold: int
    tickets: int


@pytest.fixture
def show_id(dsn: str) -> int:
    """A show with SEATS seats, none sold."""
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "INSERT INTO shows (title, capacity) VALUES ('Late show', %s) RETURNING show_id",
            (SEATS,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def race(dsn: str, show_id: int, buy: Buy, *, buyers: int, seat: Callable[[int], int]) -> Outcome:
    """Release `buyers` buyers at the same instant; buyer n asks for seat `seat(n)`."""

    def attempt(conn: Conn, n: int) -> type[Exception] | None:
        try:
            buy(conn, show_id, seat(n), f"buyer-{n}")
        except (SoldOut, SeatTaken) as refused:
            return type(refused)
        return None

    results = release_together(dsn, buyers, attempt)  # re-raises any other error

    with psycopg.connect(dsn) as conn:
        sold = conn.execute("SELECT sold FROM shows WHERE show_id = %s", (show_id,)).fetchone()
        tickets = conn.execute(
            "SELECT count(*) FROM tickets WHERE show_id = %s", (show_id,)
        ).fetchone()
    assert sold is not None
    assert tickets is not None
    return Outcome(
        successes=results.count(None),
        sold_out=results.count(SoldOut),
        seat_taken=results.count(SeatTaken),
        sold=sold[0],
        tickets=tickets[0],
    )


# A2.1 · The last seat, three ways


@pytest.mark.parametrize("buy", CORRECT)
def test_fifty_buyers_ten_seats(
    dsn: str, show_id: int, buy: Buy, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=transactions.__name__)

    outcome = race(dsn, show_id, buy, buyers=BUYERS, seat=lambda n: n)

    retries = sum(1 for r in caplog.records if r.name == transactions.__name__)
    print(f"[retries] {buy.__name__}: {retries} attempts hit a serialization failure")
    assert outcome == Outcome(
        successes=SEATS, sold_out=BUYERS - SEATS, seat_taken=0, sold=SEATS, tickets=SEATS
    )


@pytest.mark.demonstration
def test_naive_oversells(dsn: str, show_id: int) -> None:
    """Demonstrates the defect in reading 2.2: check-then-act sells seats that do not exist.

    This test passes because buy_naive is wrong. If it ever fails, the race was not reproduced;
    it does not mean buy_naive became safe.
    """
    outcome = race(dsn, show_id, seats.buy_naive, buyers=BUYERS, seat=lambda n: n)

    assert outcome.successes > SEATS  # more buyers told yes than there are seats
    assert outcome.tickets > SEATS  # and they all hold a ticket
    assert outcome.sold < outcome.tickets  # while the counter lost some of the sales


@pytest.mark.parametrize("buy", ALL)
def test_sold_out_show_refuses_and_changes_nothing(dsn: str, show_id: int, buy: Buy) -> None:
    with psycopg.connect(dsn) as conn:
        for seat in range(SEATS):
            buy(conn, show_id, seat, f"buyer-{seat}")

        with pytest.raises(SoldOut):
            buy(conn, show_id, SEATS, "one too many")

        row = conn.execute(
            "SELECT sold, (SELECT count(*) FROM tickets) FROM shows WHERE show_id = %s",
            (show_id,),
        ).fetchone()
    assert row == (SEATS, SEATS)


# A2.2 · The same seat twice


@pytest.mark.parametrize("buy", CORRECT)
def test_twenty_buyers_one_seat(dsn: str, show_id: int, buy: Buy) -> None:
    """Twenty buyers ask for seat 7 at once: one ticket, nineteen SeatTaken, sold is 1.

    UNIQUE (show_id, seat_no) lets only one INSERT of seat 7 succeed. Every loser has already
    added 1 to `sold`; `raise SeatTaken(...)` in `_insert_ticket` carries the failure out of
    the buyer's `with conn.transaction()` block, which rolls that increment back.
    """
    outcome = race(dsn, show_id, buy, buyers=20, seat=lambda _: 7)

    assert outcome == Outcome(successes=1, sold_out=0, seat_taken=19, sold=1, tickets=1)
