"""A2.3 · Write skew: ushers going off duty."""

from collections.abc import Callable

from training.day02.transactions import Conn, run_serializable

type GoOffDuty = Callable[[Conn, str], None]


class LastUsher(Exception):
    pass


def go_off_duty_repeatable_read(conn: Conn, usher: str) -> None:
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        _check_and_leave(conn, usher)


def go_off_duty_serializable(conn: Conn, usher: str) -> None:
    def work(c: Conn) -> None:
        _check_and_leave(c, usher)

    run_serializable(conn, work)


def go_off_duty_locked(conn: Conn, usher: str) -> None:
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
    row = conn.execute("SELECT show_id, on_duty FROM ushers WHERE usher = %s", (usher,)).fetchone()
    if row is None:
        raise LookupError(f"no usher {usher}")
    show_id, on_duty = row
    if not on_duty:
        return
    counted = conn.execute(
        "SELECT count(*) FROM ushers WHERE show_id = %s AND on_duty", (show_id,)
    ).fetchone()
    assert counted is not None
    if counted[0] <= 1:
        raise LastUsher(f"{usher} is the last usher on duty for show {show_id}")
    conn.execute("UPDATE ushers SET on_duty = false WHERE usher = %s", (usher,))
