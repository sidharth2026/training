"""A2.1 · Selling the last seats of a show to many buyers at once.

Four versions of the same purchase:

- `buy_naive` is the check-then-act race from reading 2.2. It is wrong, and is kept so a test
  can demonstrate the oversell.
- `buy_atomic`, `buy_locked` and `buy_serializable` are fixes 1, 2 and 4 from reading 2.5.
  Fix 3, the constraints, sits under all of them in the table definitions.

Every version has the same signature, `Buy`, so one race test can be run against each.
"""

from collections.abc import Callable

from psycopg import errors

from training.day02.transactions import Conn, run_serializable

type Buy = Callable[[Conn, int, int, str], int]


class SoldOut(Exception):
    """The show has no seats left."""


class SeatTaken(Exception):
    """Somebody already holds this seat number for this show."""


def buy_naive(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """WRONG under concurrency: reads `sold`, decides in Python, then writes. See reading 2.2."""
    with conn.transaction():
        return _check_then_act(conn, show_id, seat_no, buyer)


def buy_atomic(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """One conditional UPDATE decides. The database compares sold with capacity, not Python."""
    with conn.transaction():
        claimed = conn.execute(
            "UPDATE shows SET sold = sold + 1"
            " WHERE show_id = %s AND sold < capacity"
            " RETURNING sold",
            (show_id,),
        ).fetchone()
        if claimed is None:
            raise SoldOut(f"show {show_id}")
        return _insert_ticket(conn, show_id, seat_no, buyer)


def buy_locked(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """Lock the show row first, then check and write while nobody else can."""
    with conn.transaction():
        row = conn.execute(
            "SELECT capacity, sold FROM shows WHERE show_id = %s FOR UPDATE", (show_id,)
        ).fetchone()
        if row is None:
            raise LookupError(f"no show {show_id}")
        capacity, sold = row
        if sold >= capacity:
            raise SoldOut(f"show {show_id}")
        conn.execute("UPDATE shows SET sold = %s WHERE show_id = %s", (sold + 1, show_id))
        return _insert_ticket(conn, show_id, seat_no, buyer)


def buy_serializable(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """The naive check-then-act, made safe by SERIALIZABLE and a retry of the whole transaction."""

    def work(c: Conn) -> int:
        return _check_then_act(c, show_id, seat_no, buyer)

    return run_serializable(conn, work)


def _check_then_act(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """Read `sold`, decide in Python, write. Safe only when the caller isolates it."""
    row = conn.execute("SELECT capacity, sold FROM shows WHERE show_id = %s", (show_id,)).fetchone()
    if row is None:
        raise LookupError(f"no show {show_id}")
    capacity, sold = row
    if sold >= capacity:  # check
        raise SoldOut(f"show {show_id}")
    conn.execute("UPDATE shows SET sold = %s WHERE show_id = %s", (sold + 1, show_id))  # act
    return _insert_ticket(conn, show_id, seat_no, buyer)


def _insert_ticket(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    """Insert the ticket. The unique constraint decides who gets a seat number (fix 3)."""
    try:
        row = conn.execute(
            "INSERT INTO tickets (show_id, seat_no, buyer) VALUES (%s, %s, %s) RETURNING ticket_id",
            (show_id, seat_no, buyer),
        ).fetchone()
    except errors.UniqueViolation as exc:
        raise SeatTaken(f"show {show_id} seat {seat_no}") from exc
    assert row is not None
    return int(row[0])
