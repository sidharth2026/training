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
    successes: int
    sold_out: int
    seat_taken: int
    sold: int
    tickets: int


@pytest.fixture
def show_id(dsn: str) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "INSERT INTO shows (title, capacity) VALUES ('Late show', %s) RETURNING show_id",
            (SEATS,),
        ).fetchone()
    assert row is not None
    return int(row[0])


def race(dsn: str, show_id: int, buy: Buy, *, buyers: int, seat: Callable[[int], int]) -> Outcome:
    def attempt(conn: Conn, n: int) -> type[Exception] | None:
        try:
            buy(conn, show_id, seat(n), f"buyer-{n}")
        except (SoldOut, SeatTaken) as refused:
            return type(refused)
        return None

    results = release_together(dsn, buyers, attempt)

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
    outcome = race(dsn, show_id, seats.buy_naive, buyers=BUYERS, seat=lambda n: n)

    assert outcome.successes > SEATS
    assert outcome.tickets > SEATS
    assert outcome.sold < outcome.tickets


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
    outcome = race(dsn, show_id, buy, buyers=20, seat=lambda _: 7)

    assert outcome == Outcome(successes=1, sold_out=0, seat_taken=19, sold=1, tickets=1)
