"""A2.1 · Selling the last seats of a show to many buyers at once."""

from collections.abc import Callable

from psycopg import errors

from training.day02.transactions import Conn, run_serializable

type Buy = Callable[[Conn, int, int, str], int]


class SoldOut(Exception):
    pass


class SeatTaken(Exception):
    pass


def buy_naive(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    with conn.transaction():
        return _check_then_act(conn, show_id, seat_no, buyer)


def buy_atomic(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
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
    def work(c: Conn) -> int:
        return _check_then_act(c, show_id, seat_no, buyer)

    return run_serializable(conn, work)


def _check_then_act(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    row = conn.execute("SELECT capacity, sold FROM shows WHERE show_id = %s", (show_id,)).fetchone()
    if row is None:
        raise LookupError(f"no show {show_id}")
    capacity, sold = row
    if sold >= capacity:
        raise SoldOut(f"show {show_id}")
    conn.execute("UPDATE shows SET sold = %s WHERE show_id = %s", (sold + 1, show_id))
    return _insert_ticket(conn, show_id, seat_no, buyer)


def _insert_ticket(conn: Conn, show_id: int, seat_no: int, buyer: str) -> int:
    try:
        row = conn.execute(
            "INSERT INTO tickets (show_id, seat_no, buyer) VALUES (%s, %s, %s) RETURNING ticket_id",
            (show_id, seat_no, buyer),
        ).fetchone()
    except errors.UniqueViolation as exc:
        raise SeatTaken(f"show {show_id} seat {seat_no}") from exc
    assert row is not None
    return int(row[0])
