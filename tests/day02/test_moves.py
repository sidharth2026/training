"""A2.6 · A deadlock, then none: two shows, seats moved both ways at once."""

import logging
import threading
from dataclasses import dataclass

import psycopg
import pytest
from psycopg import errors

from tests.day02.racing import release_together
from training.day02 import moves, transactions
from training.day02.moves import CannotMove, Move
from training.day02.transactions import Conn

ROUNDS = 100
SOLD = 50

NAIVE = pytest.param(moves.move_seats_naive, id="naive")
ORDERED = pytest.param(moves.move_seats, id="ordered")


@dataclass(frozen=True)
class Rounds:
    moved: int
    deadlocks: int
    sold: tuple[int, int]


@pytest.fixture
def shows(dsn: str) -> tuple[int, int]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "INSERT INTO shows (title, capacity, sold)"
            " VALUES ('Matinee', 100, %s), ('Evening', 100, %s) RETURNING show_id",
            (SOLD, SOLD),
        ).fetchall()
    first, second = sorted(row[0] for row in rows)
    return first, second


def sold(dsn: str, shows: tuple[int, int]) -> tuple[int, int]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "SELECT sold FROM shows WHERE show_id = ANY(%s) ORDER BY show_id", (list(shows),)
        ).fetchall()
    first, second = (row[0] for row in rows)
    return first, second


def opposite_moves(dsn: str, shows: tuple[int, int], move: Move, rounds: int) -> Rounds:
    every_round = threading.Barrier(2, timeout=30)
    deadlocked = threading.Event()

    def mover(conn: Conn, n: int) -> tuple[int, int]:
        source, target = shows if n == 0 else shows[::-1]
        moved = deadlocks = 0
        try:
            for _ in range(rounds):
                every_round.wait()
                if deadlocked.is_set():
                    break
                try:
                    move(conn, source, target, 1)
                except errors.DeadlockDetected:
                    deadlocked.set()
                    deadlocks += 1
                else:
                    moved += 1
        except BaseException:
            every_round.abort()
            raise
        return moved, deadlocks

    results = release_together(dsn, 2, mover)
    return Rounds(
        moved=sum(m for m, _ in results),
        deadlocks=sum(d for _, d in results),
        sold=sold(dsn, shows),
    )


def test_opposite_moves_never_deadlock(
    dsn: str, shows: tuple[int, int], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=transactions.__name__)

    outcome = opposite_moves(dsn, shows, moves.move_seats, ROUNDS)

    retries = [r.getMessage() for r in caplog.records if r.name == transactions.__name__]
    assert retries == []
    assert outcome == Rounds(moved=2 * ROUNDS, deadlocks=0, sold=(SOLD, SOLD))


@pytest.mark.demonstration
def test_naive_opposite_moves_deadlock(dsn: str, shows: tuple[int, int]) -> None:
    outcome = opposite_moves(dsn, shows, moves.move_seats_naive, ROUNDS)

    assert outcome.deadlocks == 1
    assert sum(outcome.sold) == 2 * SOLD


@pytest.mark.parametrize("move", [NAIVE, ORDERED])
@pytest.mark.parametrize("way", ["up", "down"])
def test_a_move_changes_both_shows(dsn: str, shows: tuple[int, int], move: Move, way: str) -> None:
    source, target = shows if way == "up" else shows[::-1]
    with psycopg.connect(dsn) as conn:
        move(conn, source, target, 10)

    after = dict(zip(shows, sold(dsn, shows), strict=True))
    assert after == {source: SOLD - 10, target: SOLD + 10}


@pytest.mark.parametrize("move", [NAIVE, ORDERED])
@pytest.mark.parametrize(
    "seats",
    [
        pytest.param(SOLD + 1, id="more_than_sold"),
        pytest.param(100 - SOLD + 1, id="more_than_target_has_room_for"),
    ],
)
def test_a_move_the_shows_cannot_take_changes_nothing(
    dsn: str, shows: tuple[int, int], move: Move, seats: int
) -> None:
    with psycopg.connect(dsn) as conn, pytest.raises(CannotMove):
        move(conn, *shows, seats)

    assert sold(dsn, shows) == (SOLD, SOLD)


@pytest.mark.parametrize("move", [NAIVE, ORDERED])
def test_a_move_to_an_unknown_show_changes_nothing(
    dsn: str, shows: tuple[int, int], move: Move
) -> None:
    with psycopg.connect(dsn) as conn, pytest.raises(LookupError):
        move(conn, shows[0], shows[1] + 1000, 1)

    assert sold(dsn, shows) == (SOLD, SOLD)


@pytest.mark.parametrize("move", [NAIVE, ORDERED])
@pytest.mark.parametrize(
    ("to_same_show", "seats"),
    [pytest.param(True, 1, id="to_itself"), pytest.param(False, 0, id="no_seats")],
)
def test_a_meaningless_move_is_refused(
    dsn: str, shows: tuple[int, int], move: Move, to_same_show: bool, seats: int
) -> None:
    target = shows[0] if to_same_show else shows[1]
    with psycopg.connect(dsn) as conn, pytest.raises(ValueError):
        move(conn, shows[0], target, seats)
