"""A2.4 · No double-booked room.

The rule "no two bookings of one room overlap" lives in the database, as the exclusion
constraint `no_double_booking` (reading 2.9). This module does not check for overlaps itself:
any check in Python would be a check-then-act race. It inserts, and turns the constraint's
refusal into `RoomTaken`.

What the database cannot judge is refused here, before it is asked: a slot whose end is not
after its start, and times without a timezone (reading 1.7).
"""

from datetime import datetime

from psycopg import errors

from training.day02.transactions import Conn, run_with_retry

# First key of the advisory locks that queue bookings of one room, so they cannot be confused
# with advisory locks taken for anything else in this database.
_ROOM_LOCKS = 204  # day 2, exercise 4


class BookingError(Exception):
    """Base class for everything `book_room` refuses."""


class RoomTaken(BookingError):
    """The room is already booked for part of that time."""


class InvalidSlot(BookingError, ValueError):
    """The requested times cannot describe a booking. A bug in the caller, not a busy room."""


def book_room(conn: Conn, room: str, start: datetime, end: datetime, who: str) -> int:
    """Book `room` from `start` up to, not including, `end`. Returns the booking id.

    Raises InvalidSlot without touching the database if either time is naive or `end` is not
    after `start`. Raises RoomTaken if the room is booked for any part of the slot.

    Bookings of one room are inserted one at a time. Without that, overlapping inserts made at
    the same moment deadlock: each finds the other's uncommitted row while checking the
    constraint and waits for it. Retrying is not enough on its own: a deadlock takes a second
    to detect and a retry milliseconds to come back, so under a rush every attempt can collide
    again. A deadlock is still retried (reading 2.7), in case another writer ignores the queue.
    The connection must have no transaction open, so that a retry can roll back everything.
    """
    if start.tzinfo is None or end.tzinfo is None:
        raise InvalidSlot("start and end must be timezone-aware")
    if end <= start:
        raise InvalidSlot(f"end {end.isoformat()} is not after start {start.isoformat()}")

    def insert(c: Conn) -> int:
        # The queue: a lock per room, held until commit. There is no rooms table whose row could
        # be locked (as the show row is in A2.3), so an advisory lock on the room's name stands
        # in for it. Two rooms whose names hash alike share a queue, which is slower, not wrong.
        c.execute("SELECT pg_advisory_xact_lock(%s::integer, hashtext(%s))", (_ROOM_LOCKS, room))
        row = c.execute(
            "INSERT INTO bookings (room, during, booked_by)"
            " VALUES (%s, tstzrange(%s, %s, '[)'), %s) RETURNING booking_id",
            (room, start, end, who),
        ).fetchone()
        assert row is not None
        return int(row[0])

    try:
        return run_with_retry(conn, insert, isolation="READ COMMITTED")
    except errors.ExclusionViolation as exc:
        # Say which room and when; leave out who holds it (reading 1.9: no personal data).
        raise RoomTaken(f"room {room} is booked during part of {start} to {end}") from exc
