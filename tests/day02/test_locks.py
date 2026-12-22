"""A2.7 · Read the locks: one session holds a row lock, another waits for it (lab 2, part 3)."""

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import psycopg
import pytest

from training.day02.locks import Lock, read_locks
from training.day02.transactions import Conn

ROW = "SELECT * FROM shows WHERE show_id = %s FOR UPDATE"


@dataclass(frozen=True)
class Sessions:
    holder: Conn
    waiter: Conn
    observer: Conn


@pytest.fixture
def sessions(dsn: str) -> Iterator[Sessions]:
    """A holder with one show's row locked and a waiter stuck behind it, plus an observer."""
    with (
        psycopg.connect(dsn, application_name="holder") as holder,
        psycopg.connect(dsn, application_name="waiter", autocommit=True) as waiter,
        psycopg.connect(dsn, autocommit=True) as observer,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        row = observer.execute(
            "INSERT INTO shows (title, capacity, sold) VALUES ('Matinee', 100, 99)"
            " RETURNING show_id"
        ).fetchone()
        assert row is not None
        waiter.execute("SET statement_timeout = '30s'")  # a broken test fails instead of hanging

        holder.execute(ROW, row)  # opens a transaction, and leaves it open
        try:
            waiting = pool.submit(waiter.execute, ROW, row)
            wait_until_waiting(observer, waiter.info.backend_pid)
            yield Sessions(holder, waiter, observer)
        finally:
            holder.rollback()  # the holder lets go...
        assert waiting.result(timeout=10).fetchone() is not None  # ...and the waiter gets its row


def wait_until_waiting(observer: Conn, pid: int) -> None:
    """Return once `pid` is waiting for a transaction to end, or fail after 10 seconds."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        row = observer.execute(
            "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()
        if row == ("Lock", "transactionid"):
            return
        time.sleep(0.01)
    pytest.fail(f"session {pid} never started waiting")


def describe(lock: Lock, names: dict[int, str]) -> tuple[str, str, str, str, bool]:
    """A row in words that stay the same from run to run: ids are replaced by whose they are."""
    target = lock.target
    if lock.kind == "transactionid":
        assert lock.owner is not None
        target = f"transaction of {names[lock.owner]}"
    elif lock.kind == "virtualxid":
        target = "its own virtual transaction"
    return (lock.session, lock.kind, target, lock.mode, lock.granted)


def test_every_lock_of_a_holder_and_a_waiter(sessions: Sessions) -> None:
    """The nine rows explained in the day 2 notebook, A2.7."""
    holder, waiter = sessions.holder.info.backend_pid, sessions.waiter.info.backend_pid

    locks = read_locks(sessions.observer, [holder, waiter])

    names = {holder: "holder", waiter: "waiter"}
    assert [describe(lock, names) for lock in locks] == [
        ("holder", "relation", "shows", "RowShareLock", True),
        ("holder", "relation", "shows_pkey", "RowShareLock", True),
        ("holder", "transactionid", "transaction of holder", "ExclusiveLock", True),
        ("holder", "virtualxid", "its own virtual transaction", "ExclusiveLock", True),
        ("waiter", "relation", "shows", "RowShareLock", True),
        ("waiter", "relation", "shows_pkey", "RowShareLock", True),
        ("waiter", "tuple", "shows (0,1)", "AccessExclusiveLock", True),
        ("waiter", "virtualxid", "its own virtual transaction", "ExclusiveLock", True),
        ("waiter", "transactionid", "transaction of holder", "ShareLock", False),
    ]


def test_the_waiter_is_shown_waiting_for_the_holder(sessions: Sessions) -> None:
    holder, waiter = sessions.holder.info.backend_pid, sessions.waiter.info.backend_pid

    locks = read_locks(sessions.observer, [holder, waiter])

    by_session = {lock.pid: lock for lock in locks}  # blocked_by and waiting_on are per session
    assert by_session[waiter].blocked_by == [holder]
    assert by_session[waiter].waiting_on == "Lock:transactionid"
    assert by_session[holder].blocked_by == []
    assert by_session[holder].waiting_on == "Client:ClientRead"  # idle, waiting for its client
