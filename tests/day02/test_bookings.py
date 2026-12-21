"""A2.4 · No double-booked room."""

import logging
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
import pytest

from tests.day02.racing import release_together
from training.day02 import transactions
from training.day02.bookings import InvalidSlot, RoomTaken, book_room
from training.day02.transactions import Conn

ROOM = "Screen 1"
TEN = datetime(2027, 1, 4, 10, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
KOLKATA = ZoneInfo("Asia/Kolkata")


def count_bookings(dsn: str, room: str = ROOM) -> int:
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT count(*) FROM bookings WHERE room = %s", (room,)).fetchone()
    assert row is not None
    return int(row[0])


def test_twenty_overlapping_requests_make_one_booking(
    dsn: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=transactions.__name__)

    def attempt(conn: Conn, n: int) -> bool:
        start = TEN + timedelta(minutes=n)  # 10:00-11:00, 10:01-11:01, ...: every pair overlaps
        try:
            book_room(conn, ROOM, start, start + HOUR, f"guest-{n}")
        except RoomTaken:
            return False
        return True

    results = release_together(dsn, 20, attempt)  # re-raises any other error

    retries = sum(1 for r in caplog.records if r.name == transactions.__name__)
    print(f"[retries] book_room: {retries} attempts hit a deadlock or serialization failure")
    assert (results.count(True), results.count(False)) == (1, 19)
    assert count_bookings(dsn) == 1


def test_back_to_back_slots_both_succeed_at_once(dsn: str) -> None:
    slots = [(TEN, TEN + HOUR), (TEN + HOUR, TEN + 2 * HOUR)]  # 10:00-11:00 and 11:00-12:00

    def attempt(conn: Conn, n: int) -> int:
        start, end = slots[n]
        return book_room(conn, ROOM, start, end, f"guest-{n}")

    release_together(dsn, 2, attempt)

    assert count_bookings(dsn) == 2


def test_other_rooms_are_free_at_the_same_time(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        book_room(conn, "Screen 1", TEN, TEN + HOUR, "guest-1")
        book_room(conn, "Screen 2", TEN, TEN + HOUR, "guest-2")

    assert (count_bookings(dsn, "Screen 1"), count_bookings(dsn, "Screen 2")) == (1, 1)


@pytest.mark.parametrize(
    ("start", "end", "allowed"),
    [
        pytest.param(TEN, TEN + HOUR, False, id="identical"),
        pytest.param(TEN + HOUR / 2, TEN + HOUR * 3 / 2, False, id="starts-inside"),
        pytest.param(TEN - HOUR / 2, TEN + HOUR / 2, False, id="ends-inside"),
        pytest.param(TEN + HOUR / 4, TEN + HOUR * 3 / 4, False, id="within"),
        pytest.param(TEN - HOUR, TEN + 2 * HOUR, False, id="surrounds"),
        pytest.param(
            TEN.astimezone(KOLKATA), (TEN + HOUR).astimezone(KOLKATA), False, id="same-hour-in-ist"
        ),
        pytest.param(TEN + HOUR, TEN + 2 * HOUR, True, id="starts-at-its-end"),
        pytest.param(TEN - HOUR, TEN, True, id="ends-at-its-start"),
    ],
)
def test_overlap_with_ten_to_eleven(
    dsn: str, start: datetime, end: datetime, allowed: bool
) -> None:
    with psycopg.connect(dsn) as conn:
        book_room(conn, ROOM, TEN, TEN + HOUR, "first")

        if allowed:
            book_room(conn, ROOM, start, end, "second")
        else:
            with pytest.raises(RoomTaken):
                book_room(conn, ROOM, start, end, "second")

        # The refusal rolled back cleanly: the same connection can still book.
        book_room(conn, ROOM, TEN + 5 * HOUR, TEN + 6 * HOUR, "third")

    assert count_bookings(dsn) == (3 if allowed else 2)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param(TEN, TEN, id="empty"),
        pytest.param(TEN + HOUR, TEN, id="backwards"),
        pytest.param(TEN.replace(tzinfo=None), TEN + HOUR, id="naive-start"),
        pytest.param(TEN, (TEN + HOUR).replace(tzinfo=None), id="naive-end"),
    ],
)
def test_impossible_slot_is_refused_before_the_database_is_asked(
    base_dsn: str, start: datetime, end: datetime
) -> None:
    conn = psycopg.connect(base_dsn)
    conn.close()  # touching it now would raise OperationalError, so InvalidSlot proves it was not

    with pytest.raises(InvalidSlot):
        book_room(conn, ROOM, start, end, "guest")
