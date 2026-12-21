"""A2.3 · Write skew: ushers going off duty.

The rule: every show keeps at least one usher on duty. Going off duty reads how many ushers are
on duty (rows it does not write), then writes only the leaving usher's own row. That is the
shape of write skew (reading 2.8): no two ushers write the same row, so nothing collides.

- `go_off_duty_repeatable_read` is the defect. Its snapshot is fixed and nothing blocks it, so
  ushers leaving together all count enough colleagues and all leave. Kept so a test can
  demonstrate it.
- `go_off_duty_serializable` runs the same check-then-act at SERIALIZABLE, which tracks what
  each transaction read, and retries the one it refuses.
- `go_off_duty_locked` stays at READ COMMITTED and locks the show row first, so the ushers of
  one show decide one at a time.

All three have the signature `GoOffDuty`, so one race test can be run against each.
"""

from collections.abc import Callable

from training.day02.transactions import Conn, run_serializable

type GoOffDuty = Callable[[Conn, str], None]


class LastUsher(Exception):
    """Going off duty would leave the show with nobody on duty."""


def go_off_duty_repeatable_read(conn: Conn, usher: str) -> None:
    """WRONG under concurrency: write skew survives REPEATABLE READ. See reading 2.8."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        _check_and_leave(conn, usher)


def go_off_duty_serializable(conn: Conn, usher: str) -> None:
    """The same check-then-act at SERIALIZABLE. Of two colliding ushers, one fails and retries."""

    def work(c: Conn) -> None:
        _check_and_leave(c, usher)

    run_serializable(conn, work)


def go_off_duty_locked(conn: Conn, usher: str) -> None:
    """READ COMMITTED, with the show row locked first: the show row becomes the queue.

    This relies on READ COMMITTED, so the level is set rather than assumed. Each statement takes
    a fresh snapshot, so the count after the lock sees every usher who left while we waited.
    At REPEATABLE READ the snapshot would be older than the wait, and the count stale.
    """
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        locked = conn.execute(
            "SELECT s.show_id FROM shows AS s JOIN ushers AS u USING (show_id)"
            " WHERE u.usher = %s FOR UPDATE OF s",
            (usher,),
        ).fetchone()
        if locked is None:
            raise LookupError(f"no usher {usher}")
        _check_and_leave(conn, usher)


def _check_and_leave(conn: Conn, usher: str) -> None:
    """Count who is on duty, decide in Python, write our own row. Safe only when isolated."""
    row = conn.execute("SELECT show_id, on_duty FROM ushers WHERE usher = %s", (usher,)).fetchone()
    if row is None:
        raise LookupError(f"no usher {usher}")
    show_id, on_duty = row
    if not on_duty:
        return  # already off duty: nothing changes, so the rule cannot break
    counted = conn.execute(
        "SELECT count(*) FROM ushers WHERE show_id = %s AND on_duty", (show_id,)
    ).fetchone()
    assert counted is not None
    if counted[0] <= 1:  # check: nobody else is on duty
        raise LastUsher(f"{usher} is the last usher on duty for show {show_id}")
    conn.execute("UPDATE ushers SET on_duty = false WHERE usher = %s", (usher,))  # act
