"""A2.6 · A deadlock, then none."""

from collections.abc import Callable

from psycopg import errors

from training.day02.transactions import Conn, run_with_retry

type Move = Callable[[Conn, int, int, int], None]


class CannotMove(Exception):
    pass


def move_seats_naive(conn: Conn, from_show: int, to_show: int, n: int) -> None:
    _check_args(from_show, to_show, n)
    with conn.transaction():
        _add_sold(conn, from_show, -n)
        _add_sold(conn, to_show, n)


def move_seats(conn: Conn, from_show: int, to_show: int, n: int) -> None:
    _check_args(from_show, to_show, n)
    change = {from_show: -n, to_show: n}

    def work(c: Conn) -> None:
        for show_id in sorted(change):
            _add_sold(c, show_id, change[show_id])

    run_with_retry(conn, work, isolation="READ COMMITTED")


def _check_args(from_show: int, to_show: int, n: int) -> None:
    if n < 1:
        raise ValueError(f"n must be at least 1, not {n}")
    if from_show == to_show:
        raise ValueError(f"cannot move seats from show {from_show} to itself")


def _add_sold(conn: Conn, show_id: int, change: int) -> None:
    try:
        row = conn.execute(
            "UPDATE shows SET sold = sold + %s WHERE show_id = %s RETURNING sold",
            (change, show_id),
        ).fetchone()
    except errors.CheckViolation as exc:
        raise CannotMove(f"show {show_id} cannot take {change:+d} sold seats") from exc
    if row is None:
        raise LookupError(f"no show {show_id}")
