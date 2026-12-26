"""A4.3: tests of the sweeper, written from its brief by someone who did not write the code."""

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import LiteralString

import psycopg
import pytest
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.pq import TransactionStatus

from tests.day02.racing import release_together
from tests.day03.test_checkout import rows, serving, silence
from tests.day04.test_holds import (
    ENDED,
    LEASE,
    WAIT_LIMIT,
    add_event,
    add_hold,
    as_stored,
    attempt,
    call_behind,
    database_time,
    hold_row,
    open_reconciliation,
    reconciliation_row,
    reserve_one,
    stop_clock,
)
from tests.day04.test_purchases import (
    END_LEASE,
    EVERYTHING,
    FAIL,
    PRICE,
    REQUEST_ID,
    BoxOffice,
    buy,
)
from training.day02.transactions import Conn
from training.day04.holds import InsufficientCapacity, confirm, release, start_payment
from training.day04.sweeper import Report, Swept, run, sweep

type Standing = tuple[str, bool]

DUE: Standing = ("held", False)
RELEASED: Standing = ("released", False)
IN_DOUBT: Standing = ("in_doubt", True)
NOBODY_PAID = "the lease ended and no payment was started"
NOT_KNOWN = "lease expired with payment outcome unknown"
INVALID_BATCHES = [0, -1, 1001, 2**63]
UNREACHABLE = "host=127.0.0.1 port=1 connect_timeout=2"

SWEEP_IN_A_PROCESS = """
import sys
import psycopg
from training.day04.sweeper import sweep
with psycopg.connect(sys.argv[1], autocommit=True) as conn:
    sweep(conn)
"""
GATE: LiteralString = """
    CREATE TABLE gate ();
    CREATE FUNCTION wait_at_the_gate() RETURNS trigger LANGUAGE plpgsql
    AS $$ BEGIN LOCK TABLE gate IN ACCESS SHARE MODE; RETURN NEW; END $$
"""
GATE_AT_THE_HOLDS: LiteralString = """
    CREATE TRIGGER gate BEFORE UPDATE ON holds
    FOR EACH ROW EXECUTE FUNCTION wait_at_the_gate()
"""
GATE_AT_THE_RECONCILIATIONS: LiteralString = """
    CREATE TRIGGER gate BEFORE INSERT ON reconciliations
    FOR EACH ROW EXECUTE FUNCTION wait_at_the_gate()
"""
GATE_WHILE_CHOOSING: LiteralString = """
    CREATE TABLE gate ();
    CREATE FUNCTION now() RETURNS timestamptz LANGUAGE plpgsql AS $$
    BEGIN
        LOCK TABLE gate IN ACCESS SHARE MODE;
        RETURN pg_catalog.now() + interval '1 hour';
    END $$
"""
BLOCKED_BY: LiteralString = """
    SELECT pid FROM pg_stat_activity
    WHERE application_name = current_setting('application_name')
    AND wait_event_type = 'Lock' AND %s = ANY (pg_blocking_pids(pid))
"""
NEXT_LEASE_TO_END: LiteralString = """
    SELECT request_id, expires_at < clock_timestamp() + interval '2 ms'
    FROM holds WHERE expires_at > clock_timestamp()
    AND state = 'held' AND payment_started_at IS NULL ORDER BY expires_at LIMIT 1
"""
FAIL_AT_ONE_RELEASE: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds
    FOR EACH ROW WHEN (NEW.request_id = 'unpaid 2') EXECUTE FUNCTION fail()
"""
FAIL_AT_ONE_DOUBT: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds
    FOR EACH ROW WHEN (NEW.request_id = 'paying 2') EXECUTE FUNCTION fail()
"""
FAIL_AT_ONE_RECONCILIATION: LiteralString = """
    CREATE TRIGGER broken BEFORE INSERT ON reconciliations
    FOR EACH ROW WHEN (NEW.request_id = 'paying 2') EXECUTE FUNCTION fail()
"""
FAIL_AT_THE_COMMIT: LiteralString = """
    CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON holds DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.request_id = 'paying 2') EXECUTE FUNCTION fail()
"""
NOTE_EVERY_STATEMENT: LiteralString = """
    CREATE TABLE noted (place text, transaction xid8, query text);
    CREATE FUNCTION note() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO noted VALUES (TG_TABLE_NAME, pg_current_xact_id(), current_query());
        RETURN NEW;
    END $$;
    CREATE TRIGGER noted BEFORE UPDATE ON holds FOR EACH ROW EXECUTE FUNCTION note();
    CREATE TRIGGER noted BEFORE INSERT ON reconciliations FOR EACH ROW EXECUTE FUNCTION note();
    CREATE FUNCTION now() RETURNS timestamptz LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO noted VALUES ('now', pg_current_xact_id(), current_query());
        RETURN pg_catalog.now();
    END $$
"""


@pytest.fixture
def worker(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield conn


def in_time[T](call: Callable[[], T]) -> T:
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(call).result(timeout=WAIT_LIMIT)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def wait_for[T](look: Callable[[], T | None], what: str) -> T:
    give_up = time.monotonic() + WAIT_LIMIT
    while time.monotonic() < give_up:
        if (found := look()) is not None:
            return found
        time.sleep(0.002)
    pytest.fail(f"{what}: not within {WAIT_LIMIT} s")


def add_overdue_holds(db: Conn, count: int) -> None:
    db.execute(
        "INSERT INTO holds"
        " (event_id, request_id, quantity, state, expires_at, payment_started_at)"
        " SELECT %s, 'r' || n, 1, 'held', clock_timestamp() - n * interval '1 second',"
        " CASE WHEN n %% 3 = 0 THEN clock_timestamp() - interval '1 hour' END"
        " FROM generate_series(1, %s) n",
        (add_event(db, count), count),
    )


def add_two_of_each(db: Conn) -> None:
    event_id = add_event(db, 4)
    for request_id in ("unpaid 1", "paying 1", "unpaid 2", "paying 2"):
        started = request_id.startswith("paying")
        add_hold(db, event_id, request_id, started=started, lease=ENDED)


def standings(db: Conn) -> dict[str, Standing]:
    found = rows(
        db,
        "SELECT h.request_id, h.state, r.hold_id IS NOT NULL AND r.resolved_at IS NULL"
        " FROM holds h LEFT JOIN reconciliations r USING (hold_id)",
    )
    return {request_id: (state, is_open) for request_id, state, is_open in found}


def settled_in_the_table(db: Conn) -> list[Swept]:
    found = rows(
        db,
        "SELECT hold_id, request_id, state FROM holds"
        " WHERE state IN ('released', 'in_doubt') ORDER BY hold_id",
    )
    return [Swept(*row) for row in found]


def by_hold(swept: list[Swept]) -> list[Swept]:
    return sorted(swept, key=lambda one: one.hold_id)


def request_ids(swept: list[Swept]) -> set[str]:
    return {one.request_id for one in swept}


def locks_held_by(observer: Conn, conn: Conn) -> int:
    row = observer.execute(
        "SELECT count(*) FROM pg_locks WHERE pid = %s", (conn.info.backend_pid,)
    ).fetchone()
    assert row is not None
    return int(row[0])


def set_clocks(observer: Conn, worker: Conn, *, now: datetime, clock: datetime) -> None:
    observer.execute(
        sql.SQL("CREATE FUNCTION now() RETURNS timestamptz LANGUAGE sql AS {}").format(
            sql.Literal(f"SELECT timestamptz '{now.isoformat()}'")
        )
    )
    stop_clock(observer, worker, clock)


def with_options(dsn: str, options: str) -> str:
    return make_conninfo(dsn, options=f"{conninfo_to_dict(dsn)['options']} {options}")


def own_functions_first(dsn: str) -> str:
    schema = conninfo_to_dict(dsn)["application_name"]
    return with_options(dsn, f"-c search_path={schema},pg_catalog")


@contextmanager
def closed_gate(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn) as gate:
        gate.execute("LOCK TABLE gate IN ACCESS EXCLUSIVE MODE")
        yield gate


def sweep_on(conn: Conn, batch: int = 100) -> list[Swept]:
    conn.autocommit = True
    return in_time(lambda: sweep(conn, batch))


@contextmanager
def sweeper_at_the_gate(
    dsn: str, observer: Conn, gate: Conn
) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    command = [sys.executable, "-c", SWEEP_IN_A_PROCESS, dsn]
    with subprocess.Popen(command, stderr=subprocess.DEVNULL) as process:

        def session() -> int | None:
            assert process.poll() is None, "the sweeper ended before it came to the gate"
            row = observer.execute(BLOCKED_BY, (gate.info.backend_pid,)).fetchone()
            return None if row is None else int(row[0])

        try:
            yield process, wait_for(session, "the sweeper at the gate")
        finally:
            process.kill()


def session_state(observer: Conn, pid: int) -> str:
    row = observer.execute("SELECT state FROM pg_stat_activity WHERE pid = %s", (pid,)).fetchone()
    return "gone" if row is None else str(row[0])


def test_an_overdue_hold_without_a_payment_is_released(worker: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 3), "r", quantity=2, lease=ENDED)
    before = hold_row(observer, "r")

    asked_at = database_time(observer)
    swept = in_time(lambda: sweep(worker))

    assert swept == [Swept(before["hold_id"], "r", "released")]
    after = hold_row(observer, "r")
    assert asked_at <= after["resolved_at"] <= database_time(observer)
    assert after == {
        **before,
        "state": "released",
        "resolved_at": after["resolved_at"],
        "evidence": NOBODY_PAID,
    }
    assert rows(observer, "SELECT * FROM reconciliations") == []
    assert worker.info.transaction_status == TransactionStatus.IDLE
    assert locks_held_by(observer, worker) == 0


def test_an_overdue_hold_with_a_payment_started_becomes_in_doubt(
    worker: Conn, observer: Conn
) -> None:
    add_hold(observer, add_event(observer, 3), "r", quantity=2, started=True, lease=ENDED)
    before = hold_row(observer, "r")

    asked_at = database_time(observer)
    swept = in_time(lambda: sweep(worker))

    assert swept == [Swept(before["hold_id"], "r", "in_doubt")]
    assert hold_row(observer, "r") == {**before, "state": "in_doubt"}
    opened = reconciliation_row(observer, "r")
    assert asked_at <= opened["opened_at"] <= database_time(observer)
    assert opened == {
        "hold_id": before["hold_id"],
        "request_id": "r",
        "reason": NOT_KNOWN,
        "opened_at": opened["opened_at"],
        "resolved_at": None,
        "resolution": None,
        "evidence": None,
    }
    assert locks_held_by(observer, worker) == 0


def test_sweeping_again_changes_nothing_and_opens_no_second_reconciliation(
    dsn: str, worker: Conn, observer: Conn
) -> None:
    add_two_of_each(observer)
    assert len(in_time(lambda: sweep(worker))) == 4
    once = rows(observer, EVERYTHING)

    assert in_time(lambda: sweep(worker)) == []
    assert in_time(lambda: run(dsn)) == Report(released=0, in_doubt=0)

    assert rows(observer, EVERYTHING) == once
    assert rows(observer, "SELECT request_id FROM reconciliations ORDER BY hold_id") == [
        ("paying 1",),
        ("paying 2",),
    ]


def test_four_sweepers_at_once_settle_every_overdue_hold_once(dsn: str, observer: Conn) -> None:
    add_overdue_holds(observer, 300)

    def sweep_until_a_batch_is_short(conn: Conn, n: int) -> list[Swept]:
        swept: list[Swept] = []
        for _ in range(100):
            batch = sweep_on(conn, 10)
            swept += batch
            if len(batch) < 10:
                return swept
        pytest.fail("the batches do not end")

    returned = release_together(dsn, 4, sweep_until_a_batch_is_short)

    assert by_hold([one for swept in returned for one in swept]) == settled_in_the_table(observer)
    assert standings(observer) == {
        f"r{n}": IN_DOUBT if n % 3 == 0 else RELEASED for n in range(1, 301)
    }


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(FAIL_AT_ONE_RELEASE, id="at a release"),
        pytest.param(FAIL_AT_ONE_DOUBT, id="at a hold in doubt"),
        pytest.param(FAIL_AT_ONE_RECONCILIATION, id="at a reconciliation"),
        pytest.param(FAIL_AT_THE_COMMIT, id="at the commit"),
    ],
)
def test_a_sweep_that_fails_in_the_middle_loses_nothing(
    worker: Conn, observer: Conn, broken: LiteralString
) -> None:
    add_two_of_each(observer)
    observer.execute(FAIL)
    observer.execute(broken)
    before = rows(observer, EVERYTHING)

    with pytest.raises(errors.RaiseException):
        in_time(lambda: sweep(worker))

    assert rows(observer, EVERYTHING) == before
    assert worker.info.transaction_status == TransactionStatus.IDLE
    assert locks_held_by(observer, worker) == 0
    observer.execute("DROP FUNCTION fail() CASCADE")
    assert by_hold(in_time(lambda: sweep(worker))) == settled_in_the_table(observer)
    assert standings(observer) == {
        "unpaid 1": RELEASED,
        "paying 1": IN_DOUBT,
        "unpaid 2": RELEASED,
        "paying 2": IN_DOUBT,
    }


@pytest.mark.parametrize(
    ("place", "process_is_killed"),
    [
        pytest.param(GATE_AT_THE_HOLDS, True, id="killed at the holds"),
        pytest.param(GATE_AT_THE_RECONCILIATIONS, True, id="killed at the reconciliations"),
        pytest.param(GATE_AT_THE_HOLDS, False, id="session ended at the holds"),
        pytest.param(GATE_AT_THE_RECONCILIATIONS, False, id="session ended at the reconciliations"),
    ],
)
def test_a_sweeper_that_dies_leaves_all_or_nothing_behind(
    dsn: str, worker: Conn, observer: Conn, place: LiteralString, process_is_killed: bool
) -> None:
    add_two_of_each(observer)
    still_due = dict.fromkeys(standings(observer), DUE)
    settled = {
        "unpaid 1": RELEASED,
        "paying 1": IN_DOUBT,
        "unpaid 2": RELEASED,
        "paying 2": IN_DOUBT,
    }
    observer.execute(GATE)
    observer.execute(place)

    with (
        closed_gate(dsn) as gate,
        sweeper_at_the_gate(dsn, observer, gate) as (process, session),
    ):
        if process_is_killed:
            process.kill()
        else:
            observer.execute("SELECT pg_terminate_backend(%s, 5000)", (session,))
        assert process.wait(timeout=WAIT_LIMIT) != 0
        gate.rollback()
        wait_for(
            lambda: True if session_state(observer, session) == "gone" else None,
            "the end of the session of the dead sweeper",
        )

    left_behind = standings(observer)
    assert left_behind in ([still_due, settled] if process_is_killed else [still_due])
    in_time(lambda: sweep(worker))
    assert standings(observer) == settled


def test_a_sweeper_that_freezes_blocks_nobody(dsn: str, observer: Conn) -> None:
    add_two_of_each(observer)
    observer.execute(GATE)
    observer.execute(GATE_AT_THE_HOLDS)

    with (
        closed_gate(dsn) as gate,
        sweeper_at_the_gate(dsn, observer, gate) as (process, session),
    ):
        process.send_signal(signal.SIGSTOP)
        os.waitpid(process.pid, os.WUNTRACED)
        gate.rollback()
        wait_for(
            lambda: True if session_state(observer, session) == "idle" else None,
            "the end of the transaction of the frozen sweeper",
        )
        observer.execute("SET lock_timeout = '2s'")
        confirm(observer, "paying 1")
        assert process.poll() is None

    assert standings(observer) == {
        "unpaid 1": RELEASED,
        "paying 1": ("confirmed", False),
        "unpaid 2": RELEASED,
        "paying 2": IN_DOUBT,
    }


def test_finding_changing_and_opening_are_one_statement(dsn: str, observer: Conn) -> None:
    add_two_of_each(observer)
    observer.execute(NOTE_EVERY_STATEMENT)

    with psycopg.connect(own_functions_first(dsn), autocommit=True) as conn:
        assert len(in_time(lambda: sweep(conn))) == 4

    assert rows(observer, "SELECT DISTINCT place FROM noted ORDER BY place") == [
        ("holds",),
        ("now",),
        ("reconciliations",),
    ]
    assert len(rows(observer, "SELECT DISTINCT transaction, query FROM noted")) == 1


def test_a_sweep_with_nothing_due_changes_nothing(dsn: str, worker: Conn, observer: Conn) -> None:
    assert in_time(lambda: sweep(worker)) == []
    event_id = add_event(observer, 2)
    add_hold(observer, event_id, "unpaid")
    add_hold(observer, event_id, "paying", started=True)
    before = rows(observer, EVERYTHING)

    assert in_time(lambda: sweep(worker)) == []
    assert in_time(lambda: run(dsn)) == Report(released=0, in_doubt=0)

    assert rows(observer, EVERYTHING) == before


def test_only_held_holds_past_their_lease_are_swept(worker: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 16)
    for state in ("held", "confirmed", "released", "in_doubt"):
        for started in (False, True):
            for lease in (LEASE, ENDED):
                request_id = f"{state}, {started=}, {'over' if lease == ENDED else 'running'}"
                add_hold(observer, event_id, request_id, state=state, started=started, lease=lease)
                if state == "in_doubt":
                    open_reconciliation(observer, request_id)
    observer.execute("INSERT INTO payments SELECT hold_id, 100, 'ch_1' FROM holds")
    due = {"held, started=False, over", "held, started=True, over"}
    others: LiteralString = """
        SELECT h::text, r::text FROM holds h LEFT JOIN reconciliations r USING (hold_id)
        WHERE h.request_id NOT LIKE 'held, %, over' ORDER BY h.hold_id
    """
    others_before = rows(observer, others)
    payments_before = rows(observer, "SELECT * FROM payments ORDER BY hold_id")
    assert len(others_before) == 14

    swept = in_time(lambda: sweep(worker))

    assert request_ids(swept) == due
    assert len(swept) == 2
    assert rows(observer, others) == others_before
    assert rows(observer, "SELECT * FROM payments ORDER BY hold_id") == payments_before
    assert standings(observer)["held, started=False, over"] == RELEASED
    assert standings(observer)["held, started=True, over"] == IN_DOUBT


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize(("microseconds", "due"), [(-1, False), (0, True), (1, True)])
def test_a_lease_that_ends_exactly_now_is_due(
    worker: Conn, observer: Conn, microseconds: int, due: bool, started: bool
) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=started)
    now = hold_row(observer, "r")["expires_at"] + timedelta(microseconds=microseconds)
    set_clocks(observer, worker, now=now, clock=now + timedelta(hours=1))
    before = rows(observer, EVERYTHING)

    swept = in_time(lambda: sweep(worker))

    if due:
        assert [one.state for one in swept] == ["in_doubt" if started else "released"]
        assert standings(observer) == {"r": IN_DOUBT if started else RELEASED}
    else:
        assert swept == []
        assert rows(observer, EVERYTHING) == before


def test_each_time_comes_from_the_clock_that_the_brief_names(worker: Conn, observer: Conn) -> None:
    add_two_of_each(observer)
    opened_at = datetime(2001, 2, 3, 4, 5, 6, tzinfo=UTC)
    resolved_at = datetime(2031, 5, 6, 7, 8, 9, 101112, tzinfo=UTC)
    observer.execute(
        "ALTER TABLE reconciliations"
        " ALTER opened_at SET DEFAULT timestamptz '2001-02-03 04:05:06+00'"
    )
    set_clocks(observer, worker, now=database_time(observer), clock=resolved_at)

    assert len(in_time(lambda: sweep(worker))) == 4

    assert hold_row(observer, "unpaid 1")["resolved_at"] == resolved_at
    assert hold_row(observer, "paying 1")["resolved_at"] is None
    assert reconciliation_row(observer, "paying 1")["opened_at"] == opened_at


def test_a_batch_takes_the_longest_overdue_first(worker: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 5)
    for minutes in (3, 5, 1, 4, 2):
        add_hold(observer, event_id, f"{minutes} min", lease=timedelta(minutes=-minutes))
    observer.execute("DROP INDEX holds_due")

    batches = [in_time(lambda: sweep(worker, 2)) for _ in range(4)]

    assert [len(batch) for batch in batches] == [2, 2, 1, 0]
    assert [request_ids(batch) for batch in batches] == [
        {"5 min", "4 min"},
        {"3 min", "2 min"},
        {"1 min"},
        set(),
    ]


def test_a_sweep_does_not_read_the_holds_that_are_not_due(worker: Conn, observer: Conn) -> None:
    add_overdue_holds(observer, 3)
    observer.execute(
        "INSERT INTO holds (event_id, request_id, quantity, state, expires_at)"
        " SELECT %s, 'live ' || n, 1, 'held', clock_timestamp() + n * interval '1 minute'"
        " FROM generate_series(1, 5000) n",
        (add_event(observer, 5000),),
    )
    observer.execute("ANALYZE holds")

    assert request_ids(in_time(lambda: sweep(worker))) == {"r1", "r2", "r3"}

    worker.execute("SELECT pg_stat_force_next_flush()")
    [(holds_read,)] = rows(
        observer,
        "SELECT seq_tup_read + idx_tup_fetch FROM pg_stat_user_tables"
        " WHERE relid = 'holds'::regclass",
    )
    assert 0 < holds_read < 500


@pytest.mark.parametrize(
    ("holds", "batch", "sizes"),
    [
        pytest.param(7, 3, [1, 3, 3], id="a short batch at the end"),
        pytest.param(6, 3, [3, 3], id="full batches only"),
        pytest.param(3, 1, [1, 1, 1], id="one by one"),
        pytest.param(101, None, [1, 100], id="the usual batch"),
        pytest.param(1001, 1000, [1, 1000], id="the largest batch"),
    ],
)
def test_a_run_settles_every_overdue_hold_in_batches(
    dsn: str, observer: Conn, holds: int, batch: int | None, sizes: list[int]
) -> None:
    add_overdue_holds(observer, holds)

    report = in_time(lambda: run(dsn) if batch is None else run(dsn, batch=batch))

    assert report == Report(released=holds - holds // 3, in_doubt=holds // 3)
    assert standings(observer) == {
        f"r{n}": IN_DOUBT if n % 3 == 0 else RELEASED for n in range(1, holds + 1)
    }
    changed_together = rows(observer, "SELECT count(*) FROM holds GROUP BY xmin::text ORDER BY 1")
    assert changed_together == [(size,) for size in sizes]


def test_a_run_that_fails_reports_the_error_of_the_database(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 3)
    for minutes, request_id in ((3, "unpaid 1"), (2, "unpaid 2"), (1, "unpaid 3")):
        add_hold(observer, event_id, request_id, lease=timedelta(minutes=-minutes))
    observer.execute(FAIL)
    observer.execute(FAIL_AT_ONE_RELEASE)

    with pytest.raises(errors.RaiseException):
        in_time(lambda: run(dsn, batch=1))

    assert standings(observer) == {"unpaid 1": RELEASED, "unpaid 2": DUE, "unpaid 3": DUE}


@pytest.mark.parametrize("started", [False, True])
def test_a_locked_hold_is_left_for_a_later_sweep(
    dsn: str, worker: Conn, observer: Conn, started: bool
) -> None:
    event_id = add_event(observer, 2)
    add_hold(observer, event_id, "locked", started=started, lease=2 * ENDED)
    add_hold(observer, event_id, "free", lease=ENDED)
    worker.execute("SET lock_timeout = '2s'")

    with psycopg.connect(dsn) as rival:
        rival.execute("UPDATE holds SET quantity = quantity WHERE request_id = 'locked'")
        assert request_ids(in_time(lambda: sweep(worker))) == {"free"}
        assert standings(observer) == {"locked": DUE, "free": RELEASED}
        rival.rollback()

    [later] = in_time(lambda: sweep(worker))
    assert later.request_id == "locked"
    assert standings(observer)["locked"] == (IN_DOUBT if started else RELEASED)


def test_locked_holds_do_not_count_towards_the_batch(
    dsn: str, worker: Conn, observer: Conn
) -> None:
    add_overdue_holds(observer, 8)
    worker.execute("SET lock_timeout = '2s'")

    with psycopg.connect(dsn) as rival:
        rival.execute("SELECT 1 FROM holds WHERE request_id IN ('r8', 'r7', 'r6') FOR UPDATE")
        assert request_ids(in_time(lambda: sweep(worker, 2))) == {"r5", "r4"}
        assert in_time(lambda: run(dsn, batch=2)) == Report(released=2, in_doubt=1)
        assert {name for name, standing in standings(observer).items() if standing == DUE} == {
            "r8",
            "r7",
            "r6",
        }

    assert in_time(lambda: run(dsn, batch=2)) == Report(released=2, in_doubt=1)


@pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
def test_a_run_works_whatever_the_default_isolation_level(
    dsn: str, observer: Conn, isolation: str
) -> None:
    event_id = add_event(observer, 3)
    add_hold(observer, event_id, "leaving", lease=ENDED)
    add_hold(observer, event_id, "unpaid", lease=ENDED)
    add_hold(observer, event_id, "paying", started=True, lease=ENDED)
    observer.execute(GATE_WHILE_CHOOSING)
    escaped = isolation.replace(" ", "\\ ")
    strict = with_options(own_functions_first(dsn), f"-c default_transaction_isolation={escaped}")
    with psycopg.connect(strict, autocommit=True) as conn:
        assert conn.execute("SHOW transaction_isolation").fetchone() == (isolation,)

    with closed_gate(dsn) as gate:
        _, report = call_behind(
            strict,
            observer,
            gate,
            lambda conn: in_time(lambda: run(strict)),
            meanwhile=lambda: release(observer, "leaving"),
        )

    assert report == Report(released=1, in_doubt=1)
    assert standings(observer) == {"leaving": RELEASED, "unpaid": RELEASED, "paying": IN_DOUBT}
    assert hold_row(observer, "leaving")["evidence"] is None


def test_a_sweep_on_a_stricter_connection_is_still_all_or_nothing(
    dsn: str, worker: Conn, observer: Conn
) -> None:
    event_id = add_event(observer, 3)
    add_hold(observer, event_id, "unpaid", lease=3 * ENDED)
    add_hold(observer, event_id, "paying", started=True, lease=2 * ENDED)
    add_hold(observer, event_id, "leaving", lease=ENDED)
    observer.execute(GATE_WHILE_CHOOSING)
    strict = with_options(
        own_functions_first(dsn), "-c default_transaction_isolation=repeatable\\ read"
    )
    nothing = {"unpaid": DUE, "paying": DUE, "leaving": RELEASED}
    everything = {"unpaid": RELEASED, "paying": IN_DOUBT, "leaving": RELEASED}

    with closed_gate(dsn) as gate, suppress(errors.SerializationFailure):
        call_behind(
            strict, observer, gate, sweep_on, meanwhile=lambda: release(observer, "leaving")
        )

    assert standings(observer) in (nothing, everything)
    in_time(lambda: sweep(worker))
    assert standings(observer) == everything


def test_a_payment_that_starts_while_the_sweep_is_choosing_is_never_released(
    dsn: str, worker: Conn, observer: Conn
) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    observer.execute(GATE_WHILE_CHOOSING)

    with closed_gate(dsn) as gate:
        _, swept = call_behind(
            own_functions_first(dsn),
            observer,
            gate,
            sweep_on,
            meanwhile=lambda: start_payment(observer, "r"),
        )

    row = hold_row(observer, "r")
    assert row["payment_started_at"] is not None
    assert swept in ([], [Swept(row["hold_id"], "r", "in_doubt")])
    assert standings(observer) == {"r": IN_DOUBT if swept else DUE}
    observer.execute(END_LEASE, ("r",))
    in_time(lambda: sweep(worker))
    assert standings(observer) == {"r": IN_DOUBT}


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda db: confirm(db, "changing"), id="confirmed"),
        pytest.param(lambda db: release(db, "changing"), id="released"),
        pytest.param(lambda db: sweep_on(db, 1), id="swept by another"),
        pytest.param(
            lambda db: db.execute(
                "UPDATE holds SET expires_at = clock_timestamp() + interval '1 day'"
                " WHERE request_id = 'changing'"
            ),
            id="given a longer lease",
        ),
    ],
)
def test_a_hold_that_changes_while_the_sweep_is_choosing_makes_room_for_the_next(
    dsn: str, observer: Conn, change: Callable[[Conn], object]
) -> None:
    event_id = add_event(observer, 2)
    add_hold(observer, event_id, "changing", lease=2 * ENDED)
    add_hold(observer, event_id, "next", lease=ENDED)
    observer.execute(GATE_WHILE_CHOOSING)
    left_by_the_other = []

    def change_it() -> None:
        change(observer)
        left_by_the_other.append(hold_row(observer, "changing"))

    with closed_gate(dsn) as gate:
        _, swept = call_behind(
            own_functions_first(dsn),
            observer,
            gate,
            lambda conn: sweep_on(conn, 1),
            meanwhile=change_it,
        )

    assert swept == [Swept(hold_row(observer, "next")["hold_id"], "next", "released")]
    assert [hold_row(observer, "changing")] == left_by_the_other
    assert standings(observer)["next"] == RELEASED


def test_a_payment_and_a_sweep_at_the_same_instant_never_both_win(dsn: str, observer: Conn) -> None:
    names = [f"r{n}" for n in range(1, 61)]
    observer.execute(
        "INSERT INTO holds (event_id, request_id, quantity, state, expires_at)"
        " SELECT %s, 'r' || n, 1, 'held',"
        " clock_timestamp() + interval '50 ms' + n * interval '3 ms'"
        " FROM generate_series(1, %s) n",
        (add_event(observer, len(names)), len(names)),
    )
    paid = dict.fromkeys(names, False)
    swept: list[Swept] = []
    give_up = time.monotonic() + WAIT_LIMIT

    def pay_at_the_last_moment(conn: Conn) -> None:
        while (row := conn.execute(NEXT_LEASE_TO_END).fetchone()) and time.monotonic() < give_up:
            name, ends_at_once = row
            if ends_at_once:
                paid[name] = attempt(partial(start_payment, conn, name)) is None

    def sweep_until_all_are_settled(conn: Conn) -> None:
        while len(swept) < len(names) and time.monotonic() < give_up:
            swept.extend(sweep_on(conn))

    def pay_or_sweep(conn: Conn, n: int) -> None:
        conn.autocommit = True
        [pay_at_the_last_moment, sweep_until_all_are_settled][n](conn)

    release_together(dsn, 2, pay_or_sweep)

    assert standings(observer) == {name: IN_DOUBT if paid[name] else RELEASED for name in names}
    assert by_hold(swept) == settled_in_the_table(observer)
    recorded = rows(observer, "SELECT request_id, payment_started_at IS NOT NULL FROM holds")
    assert dict(recorded) == paid


@pytest.mark.parametrize(
    "place",
    [
        pytest.param(GATE_AT_THE_HOLDS, id="at the holds"),
        pytest.param(GATE_AT_THE_RECONCILIATIONS, id="at the reconciliations"),
    ],
)
def test_nobody_sees_a_hold_in_doubt_without_its_reconciliation(
    dsn: str, observer: Conn, place: LiteralString
) -> None:
    add_two_of_each(observer)
    observer.execute(GATE)
    observer.execute(place)
    before = rows(observer, EVERYTHING)
    seen_meanwhile = []

    with closed_gate(dsn) as gate:
        _, swept = call_behind(
            dsn,
            observer,
            gate,
            sweep_on,
            meanwhile=lambda: seen_meanwhile.append(rows(observer, EVERYTHING)),
        )

    assert seen_meanwhile == [before]
    assert isinstance(swept, list)
    assert len(swept) == 4
    assert standings(observer) == {
        "unpaid 1": RELEASED,
        "paying 1": IN_DOUBT,
        "unpaid 2": RELEASED,
        "paying 2": IN_DOUBT,
    }


@pytest.mark.parametrize(
    ("autocommit", "statements", "status"),
    [
        pytest.param(False, [], TransactionStatus.IDLE, id="no autocommit"),
        pytest.param(
            False,
            ["UPDATE events SET name = 'renamed'"],
            TransactionStatus.INTRANS,
            id="no autocommit and a transaction open",
        ),
        pytest.param(
            True,
            ["BEGIN", "UPDATE events SET name = 'renamed'"],
            TransactionStatus.INTRANS,
            id="a transaction open",
        ),
        pytest.param(
            True, ["BEGIN", "SELECT 1 / 0"], TransactionStatus.INERROR, id="a transaction failed"
        ),
    ],
)
def test_a_connection_that_does_not_commit_by_itself_is_refused(
    dsn: str,
    observer: Conn,
    autocommit: bool,
    statements: list[LiteralString],
    status: TransactionStatus,
) -> None:
    add_two_of_each(observer)
    before = standings(observer)
    with psycopg.connect(dsn, autocommit=autocommit) as conn:
        with suppress(errors.DivisionByZero):
            for statement in statements:
                conn.execute(statement)

        with pytest.raises(RuntimeError):
            in_time(lambda: sweep(conn))

        assert conn.autocommit == autocommit
        assert conn.info.transaction_status == status
        conn.execute("COMMIT")

    assert standings(observer) == before
    renamed = status == TransactionStatus.INTRANS
    assert rows(observer, "SELECT name FROM events") == [("renamed" if renamed else "concert",)]


@pytest.mark.parametrize("started", [False, True])
def test_a_released_ticket_can_be_reserved_again_and_one_in_doubt_cannot(
    worker: Conn, observer: Conn, started: bool
) -> None:
    last_ticket = add_event(observer, 1)
    add_hold(observer, last_ticket, "first", started=started, lease=ENDED)
    in_time(lambda: sweep(worker))

    if started:
        with pytest.raises(InsufficientCapacity):
            reserve_one(worker, last_ticket, "second")
        assert standings(observer) == {"first": IN_DOUBT}
    else:
        assert reserve_one(worker, last_ticket, "second") == as_stored(observer, "second")
        assert standings(observer) == {"first": RELEASED, "second": DUE}


def test_a_hold_in_doubt_can_still_be_confirmed(worker: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=True, lease=ENDED)
    in_time(lambda: sweep(worker))
    assert standings(observer) == {"r": IN_DOUBT}

    confirm(worker, "r")

    assert standings(observer) == {"r": ("confirmed", False)}
    closed = reconciliation_row(observer, "r")
    assert (closed["reason"], closed["resolution"]) == (NOT_KNOWN, "confirmed")
    confirmed = rows(observer, EVERYTHING)
    assert in_time(lambda: sweep(worker)) == []
    assert rows(observer, EVERYTHING) == confirmed


def test_a_purchase_without_an_answer_from_paystub_ends_in_doubt(
    dsn: str, worker: Conn, observer: Conn
) -> None:
    last_ticket = add_event(observer, 1)
    with serving(silence) as url, ExitStack() as clients:
        client = BoxOffice(dsn, url, clients).open(read_timeout=0.1)

        first = buy(client, last_ticket)
        assert (first.status_code, first.json()["state"]) == (202, "held")
        assert in_time(lambda: sweep(worker)) == []

        observer.execute(END_LEASE, (REQUEST_ID,))
        assert [one.state for one in in_time(lambda: sweep(worker))] == ["in_doubt"]

        repeat = buy(client, last_ticket)
        assert repeat.status_code == 202
        assert repeat.json() == {**first.json(), "state": "in_doubt"}

    assert standings(observer) == {REQUEST_ID: IN_DOUBT}
    assert rows(observer, "SELECT amount_minor, charge_id FROM payments") == [(PRICE, None)]
    with pytest.raises(InsufficientCapacity):
        reserve_one(worker, last_ticket, "somebody else")


@pytest.mark.parametrize("batch", INVALID_BATCHES)
def test_an_invalid_batch_is_refused(dsn: str, worker: Conn, observer: Conn, batch: int) -> None:
    add_two_of_each(observer)
    before = rows(observer, EVERYTHING)
    closed = psycopg.connect(dsn, autocommit=True)
    closed.close()
    with psycopg.connect(dsn) as busy:
        busy.execute("SELECT 1")
        for conn in (worker, busy, closed):
            with pytest.raises(ValueError):
                in_time(partial(sweep, conn, batch))
        assert busy.info.transaction_status == TransactionStatus.INTRANS
    for target in (dsn, UNREACHABLE):
        with pytest.raises(ValueError):
            in_time(partial(run, target, batch=batch))

    assert rows(observer, EVERYTHING) == before
