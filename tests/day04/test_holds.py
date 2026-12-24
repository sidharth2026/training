"""A4.1: tests of the hold service, written from its brief by someone who did not write the code."""

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from psycopg import IsolationLevel, errors, sql
from psycopg.pq import TransactionStatus
from psycopg.rows import TupleRow, dict_row

from tests.day02.racing import release_together
from training.day02.transactions import Conn
from training.day04.holds import (
    Hold,
    IllegalTransition,
    InsufficientCapacity,
    PaymentAlreadyStarted,
    RequestMismatch,
    confirm,
    release,
    reserve,
    start_payment,
)

type Refusal = InsufficientCapacity | RequestMismatch | IllegalTransition
type Call = Callable[[Conn, int, str], object]

LEASE = timedelta(minutes=10)
ENDED = timedelta(minutes=-1)
WAIT_LIMIT = 10.0
NOT_CHARGED = "the provider answered: declined"
UNKNOWN_EVENT = 987_654
BLANKS = [None, "", "  ", "\t\n"]


def reserve_one(conn: Conn, event_id: int, request_id: str) -> Hold:
    return reserve(conn, event_id, request_id, 1, LEASE)


def start(conn: Conn, event_id: int, request_id: str) -> None:
    start_payment(conn, request_id)


def confirm_it(conn: Conn, event_id: int, request_id: str) -> None:
    confirm(conn, request_id)


def release_it(conn: Conn, event_id: int, request_id: str) -> None:
    release(conn, request_id)


def release_on_evidence(conn: Conn, event_id: int, request_id: str) -> None:
    release(conn, request_id, evidence=NOT_CHARGED)


def attempt[T](call: Callable[[], T]) -> T | Refusal:
    try:
        return call()
    except (InsufficientCapacity, RequestMismatch, IllegalTransition) as refusal:
        return refusal


def database_time(observer: Conn) -> datetime:
    row = observer.execute("SELECT clock_timestamp()").fetchone()
    assert row is not None
    moment = row[0]
    assert isinstance(moment, datetime)
    return moment


def add_event(db: Conn, capacity: int) -> int:
    row = db.execute(
        "INSERT INTO events (name, capacity) VALUES ('concert', %s) RETURNING event_id", (capacity,)
    ).fetchone()
    assert row is not None
    return int(row[0])


def add_hold(
    db: Conn,
    event_id: int,
    request_id: str,
    *,
    quantity: int = 1,
    state: str = "held",
    started: bool = False,
    lease: timedelta = LEASE,
) -> None:
    db.execute(
        "INSERT INTO holds (event_id, request_id, quantity, state, expires_at)"
        " VALUES (%s, %s, %s, 'held', clock_timestamp() + %s)",
        (event_id, request_id, quantity, lease),
    )
    change_hold(db, request_id, state, started=started)


def change_hold(db: Conn, request_id: str, state: str, *, started: bool = False) -> None:
    db.execute(
        "UPDATE holds SET state = %(state)s,"
        " payment_started_at = CASE WHEN %(started)s THEN clock_timestamp() END,"
        " resolved_at = CASE WHEN %(resolved)s THEN clock_timestamp() END,"
        " evidence = %(evidence)s"
        " WHERE request_id = %(request_id)s",
        {
            "state": state,
            "started": started,
            "resolved": state in ("confirmed", "released"),
            "evidence": NOT_CHARGED if state == "released" and started else None,
            "request_id": request_id,
        },
    )


def open_reconciliation(db: Conn, request_id: str) -> None:
    db.execute(
        "INSERT INTO reconciliations (hold_id, request_id, reason)"
        " SELECT hold_id, request_id, 'lease ended' FROM holds WHERE request_id = %s",
        (request_id,),
    )


def lock_event(db: Conn, event_id: int) -> None:
    db.execute("SELECT 1 FROM events WHERE event_id = %s FOR UPDATE", (event_id,))


def tables(db: Conn) -> list[list[TupleRow]]:
    return [
        db.execute("SELECT * FROM events ORDER BY event_id").fetchall(),
        db.execute("SELECT * FROM holds ORDER BY hold_id").fetchall(),
        db.execute("SELECT * FROM reconciliations ORDER BY hold_id").fetchall(),
    ]


def hold_row(db: Conn, request_id: str) -> dict[str, Any]:
    with db.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT * FROM holds WHERE request_id = %s", (request_id,))
        row = cursor.fetchone()
    assert row is not None
    return row


def reconciliation_row(db: Conn, request_id: str) -> dict[str, Any]:
    with db.cursor(row_factory=dict_row) as cursor:
        cursor.execute("SELECT * FROM reconciliations WHERE request_id = %s", (request_id,))
        row = cursor.fetchone()
    assert row is not None
    return row


def as_stored(db: Conn, request_id: str) -> Hold:
    row = hold_row(db, request_id)
    return Hold(
        hold_id=row["hold_id"],
        request_id=row["request_id"],
        quantity=row["quantity"],
        state=row["state"],
        expires_at=row["expires_at"],
    )


def stop_clock(observer: Conn, conn: Conn, moment: datetime) -> None:
    observer.execute(
        sql.SQL("CREATE FUNCTION clock_timestamp() RETURNS timestamptz LANGUAGE sql AS {}").format(
            sql.Literal(f"SELECT timestamptz '{moment.isoformat()}'")
        )
    )
    conn.execute("SELECT set_config('search_path', current_schema() || ', pg_catalog', false)")
    conn.commit()


def wait_until_blocked(observer: Conn, rival: Conn, waiting: Future[Any]) -> None:
    deadline = time.monotonic() + WAIT_LIMIT
    while time.monotonic() < deadline:
        if waiting.done():
            pytest.fail(f"the call did not wait for the other session: {waiting.result()!r}")
        row = observer.execute(
            "SELECT EXISTS (SELECT FROM pg_stat_activity"
            " WHERE application_name = current_setting('application_name')"
            " AND wait_event_type = 'Lock' AND %s = ANY (pg_blocking_pids(pid)))",
            (rival.info.backend_pid,),
        ).fetchone()
        assert row is not None
        if row[0]:
            return
    pytest.fail(f"the call neither returned nor waited for the other session in {WAIT_LIMIT} s")


def call_behind[T](
    dsn: str,
    observer: Conn,
    rival: Conn,
    call: Callable[[Conn], T],
    *,
    meanwhile: Callable[[], object] = lambda: None,
    isolation: IsolationLevel | None = None,
) -> tuple[datetime, T | Refusal]:
    def run() -> T | Refusal:
        with psycopg.connect(dsn) as conn:
            conn.isolation_level = isolation
            return attempt(lambda: call(conn))

    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(run)
        try:
            wait_until_blocked(observer, rival, waiting)
            meanwhile()
            let_go_at = database_time(observer)
            rival.commit()
        finally:
            rival.rollback()
        return let_go_at, waiting.result(timeout=2 * WAIT_LIMIT)


@pytest.mark.parametrize("autocommit", [False, True])
def test_twenty_buyers_for_five_tickets_get_exactly_five_holds(
    dsn: str, observer: Conn, autocommit: bool
) -> None:
    event_id = add_event(observer, 5)

    def buy(conn: Conn, n: int) -> Hold | Refusal:
        conn.autocommit = autocommit
        return attempt(lambda: reserve_one(conn, event_id, f"buyer-{n}"))

    results = release_together(dsn, 20, buy)

    sold = [result for result in results if isinstance(result, Hold)]
    assert len(sold) == 5
    assert sum(isinstance(result, InsufficientCapacity) for result in results) == 15
    stored = observer.execute("SELECT request_id FROM holds WHERE state = 'held'").fetchall()
    assert sorted(row[0] for row in stored) == sorted(hold.request_id for hold in sold)


def test_ten_copies_of_one_request_get_the_same_hold(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 2)

    results = release_together(dsn, 10, lambda conn, n: reserve(conn, event_id, "r", 2, LEASE))

    assert results == [as_stored(observer, "r")] * 10
    assert observer.execute("SELECT count(*) FROM holds").fetchone() == (1,)


@pytest.mark.parametrize("isolation", [IsolationLevel.REPEATABLE_READ, IsolationLevel.SERIALIZABLE])
def test_a_connection_set_to_another_isolation_level_cannot_oversell(
    dsn: str, observer: Conn, isolation: IsolationLevel
) -> None:
    event_id = add_event(observer, 1)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, event_id)
        add_hold(rival, event_id, "rival")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: reserve_one(conn, event_id, "late"),
            isolation=isolation,
        )

    assert isinstance(result, InsufficientCapacity)
    assert observer.execute("SELECT request_id FROM holds").fetchall() == [("rival",)]


def test_a_reservation_counts_the_hold_it_waited_for(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 1)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, event_id)
        add_hold(rival, event_id, "rival")
        _, result = call_behind(
            dsn, observer, rival, lambda conn: reserve_one(conn, event_id, "late")
        )

    assert isinstance(result, InsufficientCapacity)
    assert observer.execute("SELECT request_id FROM holds").fetchall() == [("rival",)]


def test_a_new_hold_is_stored_as_it_is_returned(conn: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 5)

    before = database_time(observer)
    hold = reserve(conn, event_id, "r", 3, LEASE)
    after = database_time(observer)

    assert hold == as_stored(observer, "r")
    assert (hold.request_id, hold.quantity, hold.state) == ("r", 3, "held")
    assert before + LEASE <= hold.expires_at <= after + LEASE
    row = hold_row(observer, "r")
    assert row["event_id"] == event_id
    assert (row["payment_started_at"], row["resolved_at"], row["evidence"]) == (None, None, None)


def test_the_last_ticket_is_sold_and_not_one_more(conn: Conn, observer: Conn) -> None:
    sold_out_event = add_event(observer, 4)
    add_hold(observer, sold_out_event, "elsewhere", quantity=4)
    event_id = add_event(observer, 3)

    with pytest.raises(InsufficientCapacity):
        reserve(conn, event_id, "too-many", 4, LEASE)
    assert reserve(conn, event_id, "a", 2, LEASE).state == "held"
    with pytest.raises(InsufficientCapacity):
        reserve(conn, event_id, "b", 2, LEASE)
    assert reserve(conn, event_id, "c", 1, LEASE).state == "held"
    with pytest.raises(InsufficientCapacity):
        reserve(conn, event_id, "d", 1, LEASE)

    stored = observer.execute(
        "SELECT request_id, quantity FROM holds WHERE event_id = %s ORDER BY hold_id", (event_id,)
    ).fetchall()
    assert stored == [("a", 2), ("c", 1)]


@pytest.mark.parametrize("quantity", [1, 3])
def test_a_repeat_with_another_quantity_is_refused(
    conn: Conn, observer: Conn, quantity: int
) -> None:
    event_id = add_event(observer, 10)
    reserve(conn, event_id, "r", 2, LEASE)
    before = tables(observer)

    with pytest.raises(RequestMismatch):
        reserve(conn, event_id, "r", quantity, LEASE)

    assert tables(observer) == before


def test_a_repeat_for_another_event_is_refused(conn: Conn, observer: Conn) -> None:
    first, second = add_event(observer, 10), add_event(observer, 10)
    reserve_one(conn, first, "r")
    before = tables(observer)

    with pytest.raises(RequestMismatch):
        reserve_one(conn, second, "r")

    assert tables(observer) == before


def test_one_request_id_for_two_events_at_once_makes_one_hold(dsn: str, observer: Conn) -> None:
    events = [add_event(observer, 10), add_event(observer, 10)]

    results = release_together(
        dsn, 10, lambda conn, n: attempt(lambda: reserve_one(conn, events[n % 2], "r"))
    )

    assert observer.execute("SELECT count(*) FROM holds").fetchone() == (1,)
    stored = as_stored(observer, "r")
    winner = events.index(hold_row(observer, "r")["event_id"])
    assert [result for n, result in enumerate(results) if n % 2 == winner] == [stored] * 5
    losers = [result for n, result in enumerate(results) if n % 2 != winner]
    assert all(isinstance(result, RequestMismatch) for result in losers)


def test_a_request_id_that_another_event_is_taking_is_a_mismatch(dsn: str, observer: Conn) -> None:
    first, second = add_event(observer, 10), add_event(observer, 10)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, first)
        add_hold(rival, first, "r")
        _, result = call_behind(dsn, observer, rival, lambda conn: reserve_one(conn, second, "r"))

    assert isinstance(result, RequestMismatch)
    assert hold_row(observer, "r")["event_id"] == first


def test_a_request_id_that_another_event_gave_up_is_free(dsn: str, observer: Conn) -> None:
    first, second = add_event(observer, 10), add_event(observer, 10)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, first)
        add_hold(rival, first, "r")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: reserve_one(conn, second, "r"),
            meanwhile=rival.rollback,
        )

    assert result == as_stored(observer, "r")
    assert hold_row(observer, "r")["event_id"] == second


@pytest.mark.parametrize(("quantity", "matches"), [(1, True), (2, False)])
def test_a_repeat_that_waited_is_compared_with_the_hold_it_waited_for(
    dsn: str, observer: Conn, quantity: int, matches: bool
) -> None:
    event_id = add_event(observer, 1)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, event_id)
        add_hold(rival, event_id, "r", quantity=1)
        _, result = call_behind(
            dsn, observer, rival, lambda conn: reserve(conn, event_id, "r", quantity, LEASE)
        )

    assert observer.execute("SELECT quantity FROM holds").fetchall() == [(1,)]
    if matches:
        assert result == as_stored(observer, "r")
    else:
        assert isinstance(result, RequestMismatch)


@pytest.mark.parametrize("lease", [LEASE, ENDED])
@pytest.mark.parametrize("state", ["held", "confirmed", "released", "in_doubt"])
def test_a_repeat_returns_the_hold_in_the_state_it_has_reached(
    conn: Conn, observer: Conn, state: str, lease: timedelta
) -> None:
    event_id = add_event(observer, 2)
    add_hold(observer, event_id, "r", quantity=2, state=state, started=True, lease=lease)
    if state == "released":
        add_hold(observer, event_id, "next buyer", quantity=2)
    before = tables(observer)

    hold = reserve(conn, event_id, "r", 2, 3 * LEASE)

    assert hold.state == state
    assert hold == as_stored(observer, "r")
    assert tables(observer) == before


@pytest.mark.parametrize("state", ["held", "confirmed", "released", "in_doubt"])
def test_only_released_holds_free_their_tickets(conn: Conn, observer: Conn, state: str) -> None:
    event_id = add_event(observer, 3)
    add_hold(observer, event_id, "earlier", quantity=2, state=state)
    before = tables(observer)

    if state == "released":
        assert reserve(conn, event_id, "r", 3, LEASE) == as_stored(observer, "r")
    else:
        with pytest.raises(InsufficientCapacity):
            reserve(conn, event_id, "r", 2, LEASE)
        assert tables(observer) == before


def test_a_hold_past_its_lease_still_counts(conn: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 1)
    add_hold(observer, event_id, "expired", lease=ENDED)
    before = tables(observer)

    with pytest.raises(InsufficientCapacity):
        reserve_one(conn, event_id, "r")

    assert tables(observer) == before


def test_waiting_for_the_event_does_not_shorten_the_lease(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 1)
    with psycopg.connect(dsn) as rival:
        lock_event(rival, event_id)
        let_go_at, result = call_behind(
            dsn, observer, rival, lambda conn: reserve_one(conn, event_id, "r")
        )

    assert isinstance(result, Hold)
    assert let_go_at + LEASE <= result.expires_at <= database_time(observer) + LEASE


@pytest.mark.parametrize(
    ("event", "quantity"),
    [("unknown", 1), ("sold out", 1), ("same", 100), ("roomy", 100)],
)
def test_a_known_request_id_is_checked_before_the_event_and_the_capacity(
    conn: Conn, observer: Conn, event: str, quantity: int
) -> None:
    events = {
        "unknown": UNKNOWN_EVENT,
        "sold out": add_event(observer, 0),
        "same": add_event(observer, 5),
        "roomy": add_event(observer, 5),
    }
    add_hold(observer, events["same"], "r")
    before = tables(observer)

    with pytest.raises(RequestMismatch):
        reserve(conn, events[event], "r", quantity, LEASE)

    assert tables(observer) == before


@pytest.mark.parametrize("started", [False, True])
def test_start_payment_on_an_expired_lease_is_refused(
    conn: Conn, observer: Conn, started: bool
) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=started, lease=ENDED)
    before = tables(observer)

    with pytest.raises(IllegalTransition) as refused:
        start_payment(conn, "r")

    assert not isinstance(refused.value, PaymentAlreadyStarted)
    assert tables(observer) == before


@pytest.mark.parametrize("started", [False, True])
@pytest.mark.parametrize("state", ["confirmed", "released", "in_doubt"])
def test_start_payment_is_refused_unless_the_hold_is_held(
    conn: Conn, observer: Conn, state: str, started: bool
) -> None:
    add_hold(observer, add_event(observer, 1), "r", state=state, started=started)
    before = tables(observer)

    with pytest.raises(IllegalTransition) as refused:
        start_payment(conn, "r")

    assert not isinstance(refused.value, PaymentAlreadyStarted)
    assert tables(observer) == before


@pytest.mark.parametrize(("microseconds", "allowed"), [(-1, True), (0, False), (1, False)])
def test_a_lease_that_ends_exactly_now_has_ended(
    conn: Conn, observer: Conn, microseconds: int, allowed: bool
) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    moment = hold_row(observer, "r")["expires_at"] + timedelta(microseconds=microseconds)
    stop_clock(observer, conn, moment)
    before = tables(observer)

    if allowed:
        start_payment(conn, "r")
        assert hold_row(observer, "r")["payment_started_at"] == moment
    else:
        with pytest.raises(IllegalTransition):
            start_payment(conn, "r")
        assert tables(observer) == before


def test_a_lease_that_ends_while_start_payment_waits_has_ended(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    with psycopg.connect(dsn) as rival:
        rival.execute("UPDATE holds SET quantity = quantity")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: start_payment(conn, "r"),
            meanwhile=lambda: rival.execute("UPDATE holds SET expires_at = clock_timestamp()"),
        )

    assert isinstance(result, IllegalTransition)
    assert hold_row(observer, "r")["payment_started_at"] is None


def test_a_payment_can_be_started_only_once(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    start_payment(conn, "r")
    before = tables(observer)

    with pytest.raises(PaymentAlreadyStarted) as refused:
        start_payment(conn, "r")

    assert isinstance(refused.value, IllegalTransition)
    assert tables(observer) == before


def test_two_workers_starting_one_payment_at_once_have_one_winner(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 5)
    for request_id in ("r1", "r2", "r3", "r4", "r5"):
        add_hold(observer, event_id, request_id)

        def begin(conn: Conn, n: int, request_id: str = request_id) -> Refusal | None:
            return attempt(lambda: start_payment(conn, request_id))

        results = release_together(dsn, 2, begin)

        assert results.count(None) == 1
        assert sum(isinstance(result, PaymentAlreadyStarted) for result in results) == 1
        assert hold_row(observer, request_id)["payment_started_at"] is not None


def test_a_payment_that_had_to_wait_is_recorded_at_the_time_it_started(
    dsn: str, observer: Conn
) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    with psycopg.connect(dsn) as rival:
        rival.execute("UPDATE holds SET quantity = quantity")
        let_go_at, result = call_behind(dsn, observer, rival, lambda conn: start_payment(conn, "r"))

    assert result is None
    started_at = hold_row(observer, "r")["payment_started_at"]
    assert let_go_at <= started_at <= database_time(observer)


def test_a_started_payment_is_visible_to_others_when_the_call_returns(
    conn: Conn, observer: Conn
) -> None:
    add_hold(observer, add_event(observer, 1), "r")

    before = database_time(observer)
    start_payment(conn, "r")
    seen_by_others = hold_row(observer, "r")

    assert conn.info.transaction_status == TransactionStatus.IDLE
    assert seen_by_others["state"] == "held"
    assert before <= seen_by_others["payment_started_at"] <= database_time(observer)


@pytest.mark.parametrize("state", ["held", "in_doubt"])
def test_confirming_twice_changes_nothing(conn: Conn, observer: Conn, state: str) -> None:
    add_hold(observer, add_event(observer, 1), "r", state=state, started=True)
    if state == "in_doubt":
        open_reconciliation(observer, "r")

    asked_at = database_time(observer)
    confirm(conn, "r")
    once = tables(observer)
    confirm(conn, "r")

    assert tables(observer) == once
    row = hold_row(observer, "r")
    assert (row["state"], row["evidence"]) == ("confirmed", None)
    assert asked_at <= row["resolved_at"] <= database_time(observer)


@pytest.mark.parametrize("second_evidence", [None, "another story"])
@pytest.mark.parametrize("started", [False, True])
def test_releasing_twice_changes_nothing(
    conn: Conn, observer: Conn, started: bool, second_evidence: str | None
) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=started)

    asked_at = database_time(observer)
    release(conn, "r", evidence=NOT_CHARGED)
    once = tables(observer)
    release(conn, "r", evidence=second_evidence)

    assert tables(observer) == once
    row = hold_row(observer, "r")
    assert (row["state"], row["evidence"]) == ("released", NOT_CHARGED)
    assert asked_at <= row["resolved_at"] <= database_time(observer)


@pytest.mark.parametrize("evidence", [None, NOT_CHARGED])
def test_release_after_confirm_is_refused(conn: Conn, observer: Conn, evidence: str | None) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    confirm(conn, "r")
    before = tables(observer)

    with pytest.raises(IllegalTransition):
        release(conn, "r", evidence=evidence)

    assert tables(observer) == before


def test_confirm_after_release_is_refused(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    release(conn, "r")
    before = tables(observer)

    with pytest.raises(IllegalTransition):
        confirm(conn, "r")

    assert tables(observer) == before


def test_confirm_and_release_at_once_have_one_winner(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 3)
    for request_id in ("r1", "r2", "r3"):
        add_hold(observer, event_id, request_id)

        def settle(conn: Conn, n: int, request_id: str = request_id) -> object:
            call = confirm_it if n % 2 == 0 else release_it
            return attempt(lambda: call(conn, event_id, request_id))

        results = release_together(dsn, 10, settle)

        state = hold_row(observer, request_id)["state"]
        assert state in ("confirmed", "released")
        confirms, releases = results[0::2], results[1::2]
        won, lost = (confirms, releases) if state == "confirmed" else (releases, confirms)
        assert won == [None] * 5
        assert all(isinstance(result, IllegalTransition) for result in lost)


@pytest.mark.parametrize("started", [False, True])
def test_a_hold_can_be_confirmed_after_its_lease(conn: Conn, observer: Conn, started: bool) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=started, lease=ENDED)
    before = hold_row(observer, "r")

    confirm(conn, "r")

    after = hold_row(observer, "r")
    assert after["resolved_at"] is not None
    assert after == {**before, "state": "confirmed", "resolved_at": after["resolved_at"]}


def test_a_hold_can_be_released_after_its_lease(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", lease=ENDED)

    release(conn, "r")

    assert hold_row(observer, "r")["state"] == "released"


def test_confirming_an_in_doubt_hold_closes_its_reconciliation(conn: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 2)
    for request_id in ("r", "bystander"):
        add_hold(observer, event_id, request_id, state="in_doubt", started=True)
        open_reconciliation(observer, request_id)
    opened = reconciliation_row(observer, "r")
    bystander = (hold_row(observer, "bystander"), reconciliation_row(observer, "bystander"))

    asked_at = database_time(observer)
    confirm(conn, "r")

    assert hold_row(observer, "r")["state"] == "confirmed"
    closed = reconciliation_row(observer, "r")
    assert asked_at <= closed["resolved_at"] <= database_time(observer)
    assert closed == {
        **opened,
        "resolved_at": closed["resolved_at"],
        "resolution": "confirmed",
        "evidence": "payment confirmed late",
    }
    assert bystander == (
        hold_row(observer, "bystander"),
        reconciliation_row(observer, "bystander"),
    )


def test_confirm_closes_a_reconciliation_opened_while_it_waited(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=True, lease=ENDED)
    with psycopg.connect(dsn) as sweeper:
        due = sweeper.execute(
            "SELECT request_id FROM holds WHERE state = 'held' AND expires_at <= clock_timestamp()"
            " FOR UPDATE SKIP LOCKED"
        ).fetchall()
        assert due == [("r",)]
        sweeper.execute("UPDATE holds SET state = 'in_doubt' WHERE state = 'held'")
        let_go_at, result = call_behind(
            dsn,
            observer,
            sweeper,
            lambda conn: confirm(conn, "r"),
            meanwhile=lambda: open_reconciliation(sweeper, "r"),
        )

    assert result is None
    assert hold_row(observer, "r")["state"] == "confirmed"
    closed = reconciliation_row(observer, "r")
    assert (closed["resolution"], closed["evidence"]) == ("confirmed", "payment confirmed late")
    assert closed["resolved_at"] >= let_go_at


def test_confirm_locks_the_hold_before_its_reconciliation(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", state="in_doubt", started=True)
    open_reconciliation(observer, "r")
    with psycopg.connect(dsn) as rival:
        rival.execute("SELECT 1 FROM holds FOR UPDATE")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: confirm(conn, "r"),
            meanwhile=lambda: rival.execute("SELECT 1 FROM reconciliations FOR UPDATE NOWAIT"),
        )

    assert result is None
    assert reconciliation_row(observer, "r")["resolution"] == "confirmed"


def test_nobody_sees_a_confirmed_hold_with_an_open_reconciliation(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", state="in_doubt", started=True)
    open_reconciliation(observer, "r")
    seen_meanwhile: list[str] = []
    with psycopg.connect(dsn) as rival:
        rival.execute("SELECT 1 FROM reconciliations FOR UPDATE")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: confirm(conn, "r"),
            meanwhile=lambda: seen_meanwhile.append(hold_row(observer, "r")["state"]),
        )

    assert result is None
    assert seen_meanwhile == ["in_doubt"]
    assert hold_row(observer, "r")["state"] == "confirmed"
    assert reconciliation_row(observer, "r")["resolution"] == "confirmed"


def test_a_deadlock_is_retried(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", state="in_doubt", started=True)
    open_reconciliation(observer, "r")
    with psycopg.connect(dsn) as rival:
        rival.execute("SET LOCAL deadlock_timeout = '9s'")
        rival.execute("SELECT 1 FROM reconciliations FOR UPDATE")
        _, result = call_behind(
            dsn,
            observer,
            rival,
            lambda conn: confirm(conn, "r"),
            meanwhile=lambda: rival.execute("SELECT 1 FROM holds FOR UPDATE"),
        )

    assert result is None
    assert hold_row(observer, "r")["state"] == "confirmed"
    assert reconciliation_row(observer, "r")["resolution"] == "confirmed"


@pytest.mark.parametrize("blank", BLANKS)
def test_a_started_payment_is_released_only_with_evidence(
    conn: Conn, observer: Conn, blank: str | None
) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    start_payment(conn, "r")
    before = tables(observer)
    held = hold_row(observer, "r")

    with pytest.raises(IllegalTransition):
        release(conn, "r", evidence=blank)
    assert tables(observer) == before

    release(conn, "r", evidence=NOT_CHARGED)
    after = hold_row(observer, "r")
    assert after["resolved_at"] is not None
    assert after == {
        **held,
        "state": "released",
        "resolved_at": after["resolved_at"],
        "evidence": NOT_CHARGED,
    }


@pytest.mark.parametrize("blank", BLANKS)
def test_blank_evidence_is_never_stored(conn: Conn, observer: Conn, blank: str | None) -> None:
    add_hold(observer, add_event(observer, 1), "r")

    release(conn, "r", evidence=blank)

    row = hold_row(observer, "r")
    assert (row["state"], row["evidence"]) == ("released", None)


def test_start_payment_and_release_at_once_never_lose_the_payment(dsn: str, observer: Conn) -> None:
    event_id = add_event(observer, 5)
    for request_id in ("r1", "r2", "r3", "r4", "r5"):
        add_hold(observer, event_id, request_id)

        def act(conn: Conn, n: int, request_id: str = request_id) -> object:
            call = start if n == 0 else release_it
            return attempt(lambda: call(conn, event_id, request_id))

        started, released = release_together(dsn, 2, act)

        row = hold_row(observer, request_id)
        if started is None:
            assert isinstance(released, IllegalTransition)
            assert row["state"] == "held"
            assert row["payment_started_at"] is not None
        else:
            assert isinstance(started, IllegalTransition)
            assert released is None
            assert row["state"] == "released"
            assert row["payment_started_at"] is None


@pytest.mark.parametrize(
    ("found", "call", "outcome"),
    [
        ("held", start, PaymentAlreadyStarted),
        ("held", confirm_it, "confirmed"),
        ("held", release_it, IllegalTransition),
        ("held", release_on_evidence, "released"),
        ("in_doubt", start, IllegalTransition),
        ("in_doubt", confirm_it, "confirmed"),
        ("in_doubt", release_it, IllegalTransition),
        ("in_doubt", release_on_evidence, IllegalTransition),
        ("confirmed", start, IllegalTransition),
        ("confirmed", confirm_it, "confirmed"),
        ("confirmed", release_it, IllegalTransition),
        ("confirmed", release_on_evidence, IllegalTransition),
        ("released", start, IllegalTransition),
        ("released", confirm_it, IllegalTransition),
        ("released", release_it, "released"),
        ("released", release_on_evidence, "released"),
    ],
)
def test_a_call_that_waited_acts_on_the_hold_it_then_finds(
    dsn: str,
    observer: Conn,
    found: str,
    call: Call,
    outcome: str | type[IllegalTransition],
) -> None:
    event_id = add_event(observer, 1)
    add_hold(observer, event_id, "r")
    with psycopg.connect(dsn) as rival:
        change_hold(rival, "r", found, started=True)
        left_by_rival = tables(rival)
        let_go_at, result = call_behind(
            dsn, observer, rival, lambda conn: call(conn, event_id, "r")
        )

    if isinstance(outcome, str):
        assert result is None
        assert hold_row(observer, "r")["state"] == outcome
    else:
        assert isinstance(result, outcome)
        assert isinstance(result, PaymentAlreadyStarted) == (outcome is PaymentAlreadyStarted)
    if outcome in ("confirmed", "released") and outcome != found:
        assert hold_row(observer, "r")["resolved_at"] >= let_go_at
    else:
        assert tables(observer) == left_by_rival


@pytest.mark.parametrize("blank", BLANKS)
def test_the_database_refuses_a_release_without_evidence(observer: Conn, blank: str | None) -> None:
    event_id = add_event(observer, 2)
    add_hold(observer, event_id, "paying", started=True)
    add_hold(observer, event_id, "not paying")
    before = tables(observer)
    let_go = "UPDATE holds SET state = 'released', evidence = %s WHERE request_id = %s"

    with pytest.raises(errors.CheckViolation) as refused:
        observer.execute(let_go, (blank, "paying"))
    assert refused.value.diag.constraint_name == "released_on_evidence"
    assert tables(observer) == before

    observer.execute(let_go, (NOT_CHARGED, "paying"))
    observer.execute(let_go, (None, "not paying"))
    assert hold_row(observer, "paying")["state"] == "released"
    assert hold_row(observer, "not paying")["state"] == "released"


@pytest.mark.parametrize("evidence", [None, NOT_CHARGED])
def test_a_caller_cannot_release_an_in_doubt_hold(
    conn: Conn, observer: Conn, evidence: str | None
) -> None:
    add_hold(observer, add_event(observer, 1), "r", state="in_doubt", started=True)
    open_reconciliation(observer, "r")
    before = tables(observer)

    with pytest.raises(IllegalTransition):
        release(conn, "r", evidence=evidence)

    assert tables(observer) == before


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("call", [reserve_one, start, confirm_it, release_it])
def test_a_connection_with_an_open_transaction_is_refused(
    conn: Conn, observer: Conn, call: Call, known: bool
) -> None:
    event_id = add_event(observer, 5)
    add_hold(observer, event_id, "r")
    before = tables(observer)
    request_id = "r" if known and call is not reserve_one else "new"
    conn.execute("SELECT 1")

    with pytest.raises(RuntimeError):
        call(conn, event_id if known else UNKNOWN_EVENT, request_id)

    assert conn.info.transaction_status == TransactionStatus.INTRANS
    conn.commit()
    assert tables(observer) == before


@pytest.mark.parametrize("call", [reserve_one, start, confirm_it, release_it, release_on_evidence])
def test_an_unknown_event_or_request_is_refused(conn: Conn, observer: Conn, call: Call) -> None:
    add_hold(observer, add_event(observer, 5), "r")
    before = tables(observer)

    with pytest.raises(LookupError):
        call(conn, UNKNOWN_EVENT, "unknown")

    assert tables(observer) == before


@pytest.mark.parametrize(
    ("request_id", "quantity", "lease"),
    [
        ("", 1, LEASE),
        (" \t\n", 1, LEASE),
        ("r", 0, LEASE),
        ("r", -1, LEASE),
        ("r", 1, timedelta(0)),
        ("r", 1, -LEASE),
    ],
)
def test_invalid_input_is_refused_before_the_database_is_asked(
    dsn: str, conn: Conn, observer: Conn, request_id: str, quantity: int, lease: timedelta
) -> None:
    event_id = add_event(observer, 5)
    before = tables(observer)
    closed = psycopg.connect(dsn)
    closed.close()
    conn.execute("SELECT 1")

    for unusable in (closed, conn):
        with pytest.raises(ValueError):
            reserve(unusable, event_id, request_id, quantity, lease)

    conn.commit()
    assert tables(observer) == before


def test_every_recorded_time_is_the_clock_of_the_database(conn: Conn, observer: Conn) -> None:
    event_id = add_event(observer, 3)
    add_hold(observer, event_id, "late", state="in_doubt", started=True)
    open_reconciliation(observer, "late")
    moment = datetime(2031, 5, 6, 7, 8, 9, 101112, tzinfo=UTC)
    stop_clock(observer, conn, moment)

    assert reserve_one(conn, event_id, "r").expires_at == moment + LEASE
    start_payment(conn, "r")
    release(conn, "r", evidence=NOT_CHARGED)
    confirm(conn, "late")

    row = hold_row(observer, "r")
    assert (row["payment_started_at"], row["resolved_at"]) == (moment, moment)
    assert hold_row(observer, "late")["resolved_at"] == moment
    assert reconciliation_row(observer, "late")["resolved_at"] == moment


def test_due_holds_have_their_index(observer: Conn) -> None:
    row = observer.execute(
        "SELECT pg_get_indexdef(i.indexrelid), pg_get_expr(i.indpred, i.indrelid)"
        " FROM pg_index i WHERE i.indexrelid = 'holds_due'::regclass"
    ).fetchone()

    assert row is not None
    assert row[0].partition(" WHERE ")[0].endswith("holds USING btree (expires_at)")
    assert row[1] == "(state = 'held'::text)"
