"""A2.3 · Write skew: every usher of a show going off duty at once."""

import logging
from dataclasses import dataclass

import psycopg
import pytest

from tests.day02.racing import release_together
from training.day02 import transactions, ushers
from training.day02.transactions import Conn
from training.day02.ushers import GoOffDuty, LastUsher

USHERS = 10

DEFECT = pytest.param(ushers.go_off_duty_repeatable_read, id="repeatable_read")
FIXES = [
    pytest.param(ushers.go_off_duty_serializable, id="serializable"),
    pytest.param(ushers.go_off_duty_locked, id="locked"),
]


@dataclass(frozen=True)
class Outcome:
    """What a rush for the door left behind."""

    left: int
    refused: int
    on_duty: int


@pytest.fixture
def show_id(dsn: str) -> int:
    """A show with USHERS ushers, usher-0 to usher-9, all on duty."""
    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "INSERT INTO shows (title, capacity) VALUES ('Late show', 100) RETURNING show_id"
        ).fetchone()
        assert row is not None
        conn.execute(
            "INSERT INTO ushers (usher, show_id, on_duty)"
            " SELECT 'usher-' || g, %s, true FROM generate_series(0, %s) AS g",
            (row[0], USHERS - 1),
        )
    return int(row[0])


def everyone_leaves(dsn: str, show_id: int, go_off_duty: GoOffDuty) -> Outcome:
    """Every usher of the show asks to go off duty at the same instant."""

    def attempt(conn: Conn, n: int) -> bool:
        try:
            go_off_duty(conn, f"usher-{n}")
        except LastUsher:
            return False
        return True

    results = release_together(dsn, USHERS, attempt)  # re-raises any other error

    with psycopg.connect(dsn) as conn:
        row = conn.execute(
            "SELECT count(*) FROM ushers WHERE show_id = %s AND on_duty", (show_id,)
        ).fetchone()
    assert row is not None
    return Outcome(left=results.count(True), refused=results.count(False), on_duty=row[0])


@pytest.mark.parametrize("go_off_duty", FIXES)
def test_everyone_leaves_at_once_and_one_stays(
    dsn: str, show_id: int, go_off_duty: GoOffDuty, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=transactions.__name__)

    outcome = everyone_leaves(dsn, show_id, go_off_duty)

    retries = sum(1 for r in caplog.records if r.name == transactions.__name__)
    print(f"[retries] {go_off_duty.__name__}: {retries} attempts hit a serialization failure")
    assert outcome == Outcome(left=USHERS - 1, refused=1, on_duty=1)


@pytest.mark.demonstration
def test_repeatable_read_lets_everyone_leave(dsn: str, show_id: int) -> None:
    """Demonstrates write skew (reading 2.8): REPEATABLE READ does not protect the rule.

    Every usher counts ten on duty in a snapshot nobody else's update can change, and each
    writes only their own row, so there is nothing for the database to refuse. This test passes
    because go_off_duty_repeatable_read is wrong. If it ever fails, the race was not reproduced;
    it does not mean the defect is gone.
    """
    outcome = everyone_leaves(dsn, show_id, ushers.go_off_duty_repeatable_read)

    assert outcome == Outcome(left=USHERS, refused=0, on_duty=0)  # nobody left on duty


@pytest.mark.parametrize("go_off_duty", [DEFECT, *FIXES])
def test_last_usher_is_refused_and_stays_on_duty(
    dsn: str, show_id: int, go_off_duty: GoOffDuty
) -> None:
    with psycopg.connect(dsn) as conn:
        for n in range(USHERS - 1):
            go_off_duty(conn, f"usher-{n}")

        with pytest.raises(LastUsher):
            go_off_duty(conn, f"usher-{USHERS - 1}")

        go_off_duty(conn, "usher-0")  # already off duty: allowed, and changes nothing

        row = conn.execute("SELECT array_agg(usher) FROM ushers WHERE on_duty").fetchone()
    assert row == ([f"usher-{USHERS - 1}"],)


@pytest.mark.parametrize("go_off_duty", [DEFECT, *FIXES])
def test_unknown_usher_is_an_error(dsn: str, show_id: int, go_off_duty: GoOffDuty) -> None:
    with psycopg.connect(dsn) as conn, pytest.raises(LookupError):
        go_off_duty(conn, "nobody")
