"""A2.6 · A deadlock, then none.

Moving `n` sold seats from one show to another changes two rows: `sold` goes down on one and up
on the other, in one transaction. Each UPDATE locks its row until the transaction ends.

- `move_seats_naive` updates the shows in the order the caller names them. Two opposite moves at
  once, 1 to 2 and 2 to 1, each lock their first row and then wait for the other's: a deadlock
  (reading 2.7). Kept so a test can demonstrate it.
- `move_seats` updates them in ascending `show_id`, whichever way the seats go. Every move that
  needs both rows takes the lower one first, so no two can each hold what the other wants.

Both have the signature `Move`, so one test can be run against each.
"""

from collections.abc import Callable

from psycopg import errors

from training.day02.transactions import Conn, run_with_retry

type Move = Callable[[Conn, int, int, int], None]


class CannotMove(Exception):
    """The move would take a show's `sold` below 0 or above its capacity."""


def move_seats_naive(conn: Conn, from_show: int, to_show: int, n: int) -> None:
    """WRONG under concurrency: locks the two shows in the caller's order. See reading 2.7."""
    _check_args(from_show, to_show, n)
    with conn.transaction():
        _add_sold(conn, from_show, -n)
        _add_sold(conn, to_show, n)


def move_seats(conn: Conn, from_show: int, to_show: int, n: int) -> None:
    """Move `n` sold seats from one show to the other, locking the shows in ascending order.

    A deadlock is still retried (reading 2.7: prevention by convention is only as good as the
    next person's memory of it), and each retry is logged by `run_with_retry`. Between two calls
    of this function there should be none.
    """
    _check_args(from_show, to_show, n)
    change = {from_show: -n, to_show: n}

    def work(c: Conn) -> None:
        for show_id in sorted(change):  # the fixed order: lowest show_id first
            _add_sold(c, show_id, change[show_id])

    run_with_retry(conn, work, isolation="READ COMMITTED")


def _check_args(from_show: int, to_show: int, n: int) -> None:
    if n < 1:
        raise ValueError(f"n must be at least 1, not {n}")
    if from_show == to_show:
        raise ValueError(f"cannot move seats from show {from_show} to itself")


def _add_sold(conn: Conn, show_id: int, change: int) -> None:
    """Add `change` to one show's `sold`, which locks the row until the transaction ends."""
    try:
        row = conn.execute(
            "UPDATE shows SET sold = sold + %s WHERE show_id = %s RETURNING sold",
            (change, show_id),
        ).fetchone()
    except errors.CheckViolation as exc:  # sold_within_capacity: the constraint decides
        raise CannotMove(f"show {show_id} cannot take {change:+d} sold seats") from exc
    if row is None:
        raise LookupError(f"no show {show_id}")
