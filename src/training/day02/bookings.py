"""A2.4 · No double-booked room."""

from datetime import datetime

from psycopg import errors

from training.day02.transactions import Conn, run_with_retry

_ROOM_LOCKS = 204


class BookingError(Exception):
    pass


class RoomTaken(BookingError):
    pass


class InvalidSlot(BookingError, ValueError):
    pass


def book_room(conn: Conn, room: str, start: datetime, end: datetime, who: str) -> int:
    if start.tzinfo is None or end.tzinfo is None:
        raise InvalidSlot("start and end must be timezone-aware")
    if end <= start:
        raise InvalidSlot(f"end {end.isoformat()} is not after start {start.isoformat()}")

    def insert(c: Conn) -> int:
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
        raise RoomTaken(f"room {room} is booked during part of {start} to {end}") from exc
