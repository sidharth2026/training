"""A4.4: tests of the reconciler, written from its brief by someone who did not write the code."""

import logging
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import LiteralString, NamedTuple

import httpx
import psycopg
import pytest
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from psycopg import sql
from psycopg.pq import TransactionStatus
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    Provider,
    assert_refused,
    broken_connection,
    rows,
    serving,
    silence,
    status,
)
from tests.day04.test_holds import (
    ENDED,
    LEASE,
    add_event,
    add_hold,
    database_time,
    hold_row,
    open_reconciliation,
    reconciliation_row,
    wait_until_blocked,
)
from tests.day04.test_purchases import (
    END_LEASE,
    EVERYTHING,
    FAIL,
    FAIL_AT_THE_CHARGE_ID,
    PRICE,
    SETTLE_AS_NOT_CHARGED,
    BoxOffice,
    buy,
    is_logged,
    on_the_first_call,
)
from tests.day04.test_sweeper import (
    BLOCKED_BY,
    UNREACHABLE,
    own_functions_first,
    session_state,
    wait_for,
    with_options,
)
from training.day02.transactions import Conn
from training.day04.holds import confirm
from training.day04.reconciler import OpenReconciliation, Report, open_longer_than, reconcile
from training.day04.sweeper import sweep


class Standing(NamedTuple):
    state: str
    is_open: bool
    charge_id: str | None


BUYER = "tickets:client-a:key-1"
OTHER = "tickets:client-b:key-1"
THIRD = "tickets:client-b:key-2"
CHARGE_ID = "ch_881"
LIMIT = 8.0
OLD = timedelta(hours=1)
EARLY = timedelta(seconds=5)
SECOND = timedelta(seconds=1)
MICROSECOND = timedelta(microseconds=1)
NOW = datetime(2031, 5, 6, 7, 8, 9, 101112, tzinfo=UTC)

STILL = Standing("in_doubt", True, None)
STILL_WITH_CHARGE = Standing("in_doubt", True, CHARGE_ID)
CONFIRMED = Standing("confirmed", False, CHARGE_ID)
RELEASED = Standing("released", False, None)
REFUND_DUE = Standing("released", False, CHARGE_ID)

RECONCILE_IN_A_PROCESS = """
import sys
import httpx
from training.day04.reconciler import reconcile
with httpx.Client(base_url=sys.argv[2], timeout=8, trust_env=False, verify=False) as paystub:
    reconcile(sys.argv[1], paystub)
"""
OUT_OF_STEP: LiteralString = """
    SELECT h.request_id, h.state, r.hold_id IS NOT NULL
    FROM holds h
    FULL JOIN (SELECT hold_id FROM reconciliations WHERE resolved_at IS NULL) r USING (hold_id)
    WHERE (h.state = 'in_doubt') IS DISTINCT FROM (r.hold_id IS NOT NULL)
"""
STANDINGS: LiteralString = """
    SELECT h.request_id, h.state, r.hold_id IS NOT NULL AND r.resolved_at IS NULL, p.charge_id
    FROM holds h LEFT JOIN reconciliations r USING (hold_id) LEFT JOIN payments p USING (hold_id)
"""
ADD_DOUBT: LiteralString = """
    WITH hold AS (
        INSERT INTO holds
        (event_id, request_id, quantity, state, expires_at, payment_started_at)
        VALUES (%(event_id)s, %(request_id)s, 1, 'in_doubt',
                coalesce(%(now)s, clock_timestamp()) - interval '1 minute',
                coalesce(%(now)s, clock_timestamp()) - %(age)s::interval)
        RETURNING hold_id, request_id
    ), payment AS (
        INSERT INTO payments (hold_id, amount_minor, charge_id)
        SELECT hold_id, %(amount)s::bigint, %(charge_id)s FROM hold
        WHERE %(amount)s::bigint IS NOT NULL
    )
    INSERT INTO reconciliations (hold_id, request_id, reason, opened_at)
    SELECT hold_id, request_id, 'lease expired with payment outcome unknown',
           coalesce(%(now)s, clock_timestamp()) - %(open_for)s
    FROM hold RETURNING hold_id
"""
STORE_CHARGE: LiteralString = """
    UPDATE payments SET charge_id = %s
    WHERE hold_id = (SELECT hold_id FROM holds WHERE request_id = %s)
"""
SESSIONS: LiteralString = """
    SELECT a.state, a.xact_start IS NOT NULL,
           (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid)
    FROM pg_stat_activity a
    WHERE a.application_name = current_setting('application_name') AND a.pid <> pg_backend_pid()
"""
AT_THE_GATE: LiteralString = """
    SELECT pid FROM pg_stat_activity
    WHERE application_name = current_setting('application_name') AND wait_event = 'PgSleep'
"""
GATE: LiteralString = """
    CREATE TABLE gate (closed boolean);
    CREATE FUNCTION wait_at_the_gate() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        WHILE EXISTS (SELECT FROM gate) LOOP PERFORM pg_sleep(0.005); END LOOP;
        RETURN NEW;
    END $$
"""
GATE_AT: dict[str, LiteralString] = {
    "payments": """
        CREATE TRIGGER gate BEFORE INSERT OR UPDATE ON payments
        FOR EACH ROW WHEN (NEW.charge_id IS NOT NULL) EXECUTE FUNCTION wait_at_the_gate()
    """,
    "holds": """
        CREATE TRIGGER gate BEFORE UPDATE ON holds
        FOR EACH ROW EXECUTE FUNCTION wait_at_the_gate()
    """,
    "reconciliations": """
        CREATE TRIGGER gate BEFORE UPDATE ON reconciliations
        FOR EACH ROW EXECUTE FUNCTION wait_at_the_gate()
    """,
}
NOTE_EVERY_CHANGE: LiteralString = """
    CREATE TABLE noted
    (n bigint GENERATED ALWAYS AS IDENTITY, place text, transaction xid8, query text);
    CREATE FUNCTION note() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO noted (place, transaction, query)
        VALUES (TG_TABLE_NAME, pg_current_xact_id(), current_query());
        RETURN NEW;
    END $$;
    CREATE TRIGGER noted BEFORE UPDATE ON holds FOR EACH ROW EXECUTE FUNCTION note();
    CREATE TRIGGER noted BEFORE UPDATE ON payments FOR EACH ROW EXECUTE FUNCTION note();
    CREATE TRIGGER noted BEFORE UPDATE ON reconciliations FOR EACH ROW EXECUTE FUNCTION note()
"""
REFUSE_AT_THE_HOLD: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds FOR EACH ROW
    WHEN (NEW.request_id = 'tickets:client-b:key-1') EXECUTE FUNCTION fail()
"""
REFUSE_AT_THE_RECONCILIATION: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON reconciliations FOR EACH ROW
    WHEN (NEW.request_id = 'tickets:client-b:key-1') EXECUTE FUNCTION fail()
"""
REFUSE_AT_THE_COMMIT: LiteralString = """
    CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON holds DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.request_id = 'tickets:client-b:key-1') EXECUTE FUNCTION fail()
"""
REFUSE_WITH_THE_ROW_IN_THE_DETAIL: LiteralString = """
    ALTER TABLE holds ADD CONSTRAINT stays_in_doubt
    CHECK (state = 'in_doubt' OR request_id <> 'tickets:client-b:key-1')
"""
FAIL_FOR_WANT_OF_SPACE: LiteralString = """
    CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'no space left' USING ERRCODE = 'disk_full'; END $$
"""
MEND: LiteralString = """
    DROP FUNCTION IF EXISTS fail() CASCADE;
    ALTER TABLE holds DROP CONSTRAINT IF EXISTS stays_in_doubt
"""

CHARGED_OR_NOT = pytest.mark.parametrize(
    "charged", [pytest.param(True, id="charged"), pytest.param(False, id="not charged")]
)


@pytest.fixture(autouse=True)
def in_doubt_if_and_only_if_open(dsn: str) -> Iterator[None]:
    yield
    with psycopg.connect(dsn, autocommit=True) as db:
        assert rows(db, OUT_OF_STEP) == []


@pytest.fixture(scope="module")
def running_provider() -> Iterator[Provider]:
    provider = Provider()
    with serving(provider) as url:
        provider.url = url
        yield provider


@pytest.fixture
def provider(running_provider: Provider) -> Provider:
    running_provider.reset()
    return running_provider


@pytest.fixture
def paystub(provider: Provider) -> Iterator[httpx.Client]:
    with client_of(provider.url) as client:
        yield client


@pytest.fixture
def office(dsn: str, provider: Provider) -> Iterator[BoxOffice]:
    with ExitStack() as clients:
        yield BoxOffice(dsn, provider.url, clients)


def client_of(url: str, *, read_timeout: float = 5) -> httpx.Client:
    timeout = httpx.Timeout(5, read=read_timeout)
    return httpx.Client(base_url=url, timeout=timeout, trust_env=False, verify=False)


def start[T](call: Callable[[], T]) -> Future[T]:
    outcome: Future[T] = Future()

    def work() -> None:
        try:
            outcome.set_result(call())
        except BaseException as error:
            outcome.set_exception(error)

    threading.Thread(target=work, daemon=True).start()
    return outcome


def run(
    dsn: str,
    paystub: httpx.Client,
    *,
    no_charge_after: timedelta | None = None,
    limit: float = LIMIT,
) -> Report:
    if no_charge_after is None:
        return start(lambda: reconcile(dsn, paystub)).result(limit)
    return start(lambda: reconcile(dsn, paystub, no_charge_after=no_charge_after)).result(limit)


def add_doubt(
    db: Conn,
    request_id: str = BUYER,
    *,
    amount: int | None = PRICE,
    charge_id: str | None = None,
    age: timedelta | None = OLD,
    open_for: timedelta = timedelta(0),
    now: datetime | None = None,
) -> int:
    added = db.execute(
        ADD_DOUBT,
        {
            "event_id": add_event(db, 1),
            "request_id": request_id,
            "amount": amount,
            "charge_id": charge_id,
            "age": age,
            "open_for": open_for,
            "now": now,
        },
    ).fetchone()
    assert added is not None
    return int(added[0])


def charge(
    provider: Provider,
    request_id: str = BUYER,
    charge_id: str = CHARGE_ID,
    *,
    amount: int = PRICE,
    currency: str = "INR",
) -> None:
    provider.charges[request_id] = {
        "charge_id": charge_id,
        "amount_minor": amount,
        "currency": currency,
    }


def set_clock(db: Conn, moment: datetime) -> None:
    db.execute(
        sql.SQL(
            "CREATE OR REPLACE FUNCTION clock_timestamp() RETURNS timestamptz LANGUAGE sql AS {}"
        ).format(sql.Literal(f"SELECT timestamptz '{moment.isoformat()}'"))
    )


def standings(db: Conn) -> dict[str, Standing]:
    return {request_id: Standing(*rest) for request_id, *rest in rows(db, STANDINGS)}


def evidence_after(seconds: int) -> str:
    return (
        "PayStub answered 404 (no charge with that key)"
        f" {seconds} seconds after the payment was started"
    )


def asked(provider: Provider) -> list[str]:
    assert {method for method, _ in provider.calls} <= {"GET"}
    return [request_id for _, request_id in provider.calls]


def errors_in(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


@contextmanager
def closed_gate(db: Conn, place: str) -> Iterator[None]:
    db.execute(GATE)
    db.execute(GATE_AT[place])
    db.execute("INSERT INTO gate VALUES (true)")
    try:
        yield
    finally:
        db.execute("DELETE FROM gate")


def session_at_the_gate(db: Conn, has_ended: Callable[[], bool]) -> int:
    def look() -> int | None:
        assert not has_ended(), "the run ended before it came to the gate"
        found = db.execute(AT_THE_GATE).fetchone()
        return None if found is None else int(found[0])

    return wait_for(look, "the run at the gate")


def wait_until_blocked_by(db: Conn, pid: int, waiting: Future[Report]) -> None:
    def look() -> bool | None:
        assert not waiting.done(), "the run did not wait for the other session"
        return None if db.execute(BLOCKED_BY, (pid,)).fetchone() is None else True

    wait_for(look, "the run behind the other session")


@pytest.mark.parametrize("age", [pytest.param(EARLY, id="early"), pytest.param(OLD, id="late")])
def test_a_found_charge_confirms_the_hold_with_the_charge_id_as_evidence(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, age: timedelta
) -> None:
    hold_id = add_doubt(observer, age=age)
    charge(provider)
    hold, opened = hold_row(observer, BUYER), reconciliation_row(observer, BUYER)

    asked_at = database_time(observer)
    report = run(dsn, paystub)
    done_at = database_time(observer)

    assert report == Report(confirmed=1, released=0, still_in_doubt=0)
    after, closed = hold_row(observer, BUYER), reconciliation_row(observer, BUYER)
    assert after == {**hold, "state": "confirmed", "resolved_at": after["resolved_at"]}
    assert after["evidence"] is None
    assert closed == {
        **opened,
        "resolved_at": closed["resolved_at"],
        "resolution": "confirmed",
        "evidence": closed["evidence"],
    }
    assert CHARGE_ID in closed["evidence"]
    assert asked_at <= after["resolved_at"] <= done_at
    assert asked_at <= closed["resolved_at"] <= done_at
    assert rows(observer, "SELECT * FROM payments") == [(hold_id, PRICE, CHARGE_ID)]
    assert asked(provider) == [BUYER]


@pytest.mark.parametrize(
    ("no_charge_after", "age", "seconds"),
    [
        pytest.param(None, 60 * SECOND - MICROSECOND, None, id="just before"),
        pytest.param(None, 60 * SECOND, None, id="exactly then"),
        pytest.param(None, 60 * SECOND + MICROSECOND, 60, id="just after"),
        pytest.param(None, 120 * SECOND - MICROSECOND, 119, id="rounded down"),
        pytest.param(None, timedelta(days=3), 259_200, id="after days"),
        pytest.param(300 * SECOND, 300 * SECOND, None, id="exactly a longer time"),
        pytest.param(13 * SECOND, 14 * SECOND, 14, id="after a shorter time"),
        pytest.param(timedelta(0), timedelta(0), None, id="at once"),
        pytest.param(timedelta(0), MICROSECOND, 0, id="after no time"),
    ],
)
def test_no_such_charge_releases_the_hold_only_after_the_waiting_time(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    no_charge_after: timedelta | None,
    age: timedelta,
    seconds: int | None,
) -> None:
    add_doubt(observer, age=age, open_for=OLD, now=NOW)
    set_clock(observer, NOW)
    hold, opened = hold_row(observer, BUYER), reconciliation_row(observer, BUYER)
    before = rows(observer, EVERYTHING)

    report = run(own_functions_first(dsn), paystub, no_charge_after=no_charge_after)

    assert asked(provider) == [BUYER]
    if seconds is None:
        assert report == Report(confirmed=0, released=0, still_in_doubt=1)
        assert rows(observer, EVERYTHING) == before
        assert is_logged(caplog, logging.WARNING, BUYER, "404")
    else:
        assert report == Report(confirmed=0, released=1, still_in_doubt=0)
        settled = {"resolved_at": NOW, "evidence": evidence_after(seconds)}
        assert hold_row(observer, BUYER) == {**hold, "state": "released", **settled}
        assert reconciliation_row(observer, BUYER) == {
            **opened,
            "resolution": "released",
            **settled,
        }
        assert standings(observer) == {BUYER: RELEASED}


def test_the_waiting_time_counts_from_the_start_of_the_payment(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    add_doubt(observer, BUYER, age=EARLY, open_for=OLD)
    add_doubt(observer, OTHER, age=OLD, open_for=timedelta(0))
    observer.execute(
        "UPDATE holds SET created_at = clock_timestamp() - interval '2 hours',"
        " expires_at = clock_timestamp() - interval '1 hour' WHERE request_id = %s",
        (BUYER,),
    )
    observer.execute(
        "UPDATE holds SET created_at = clock_timestamp(), expires_at = clock_timestamp()"
        " WHERE request_id = %s",
        (OTHER,),
    )

    report = run(dsn, paystub)

    assert report == Report(confirmed=0, released=1, still_in_doubt=1)
    assert standings(observer) == {BUYER: STILL, OTHER: RELEASED}
    assert asked(provider) == [BUYER, OTHER]


@pytest.mark.parametrize(
    ("age", "seconds"),
    [pytest.param(59 * SECOND, None, id="too early"), pytest.param(61 * SECOND, 61, id="late")],
)
def test_the_age_is_the_one_before_the_question_and_not_after_the_answer(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    age: timedelta,
    seconds: int | None,
) -> None:
    add_doubt(observer, age=age, now=NOW)
    set_clock(observer, NOW)
    provider.during = on_the_first_call(lambda: set_clock(observer, NOW + OLD))

    report = run(own_functions_first(dsn), paystub)

    assert asked(provider) == [BUYER]
    if seconds is None:
        assert report == Report(confirmed=0, released=0, still_in_doubt=1)
        assert standings(observer) == {BUYER: STILL}
    else:
        assert report == Report(confirmed=0, released=1, still_in_doubt=0)
        assert standings(observer) == {BUYER: RELEASED}
        assert hold_row(observer, BUYER)["evidence"] == evidence_after(seconds)
        assert hold_row(observer, BUYER)["resolved_at"] == NOW + OLD


def test_our_own_record_is_read_just_before_each_question(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    add_doubt(observer, BUYER, open_for=3 * SECOND, now=NOW)
    add_doubt(observer, OTHER, open_for=2 * SECOND, now=NOW)
    add_doubt(observer, THIRD, age=10 * SECOND, open_for=SECOND, now=NOW)
    set_clock(observer, NOW)

    def time_goes_by() -> None:
        observer.execute(STORE_CHARGE, (CHARGE_ID, OTHER))
        set_clock(observer, NOW + OLD)

    provider.during = on_the_first_call(time_goes_by)

    report = run(own_functions_first(dsn), paystub)

    assert report == Report(confirmed=1, released=2, still_in_doubt=0)
    assert standings(observer) == {BUYER: RELEASED, OTHER: CONFIRMED, THIRD: RELEASED}
    assert hold_row(observer, THIRD)["evidence"] == evidence_after(3610)
    assert asked(provider) == [BUYER, THIRD]


def test_the_longest_open_are_looked_at_first(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    minutes = {"second": 4, "third": 4, "fifth": 1, "fourth": 2, "first": 5}
    for request_id, open_for in minutes.items():
        add_doubt(observer, request_id, open_for=timedelta(minutes=open_for), now=NOW)
    observer.execute("UPDATE reconciliations SET reason = 'moved' WHERE request_id = 'second'")

    assert run(dsn, paystub, no_charge_after=timedelta(days=9999)).still_in_doubt == 5

    assert asked(provider) == ["first", "second", "third", "fourth", "fifth"]


def test_with_paystub_stopped_nothing_changes(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_doubt(observer, BUYER)
    add_doubt(observer, OTHER)
    before = rows(observer, EVERYTHING)
    with serving(status(500)) as url:
        assert httpx.get(url, timeout=5, trust_env=False).status_code == 500

    with client_of(url) as nobody:
        report = run(dsn, nobody)

    assert report == Report(confirmed=0, released=0, still_in_doubt=2)
    assert rows(observer, EVERYTHING) == before
    for request_id in (BUYER, OTHER):
        assert is_logged(caplog, logging.WARNING, request_id, "ConnectError")
    charge(provider, OTHER)
    assert run(dsn, paystub) == Report(confirmed=1, released=1, still_in_doubt=0)
    assert standings(observer) == {BUYER: RELEASED, OTHER: CONFIRMED}


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        pytest.param(silence, "ReadTimeout", id="no answer"),
        pytest.param(broken_connection, "RemoteProtocolError", id="broken connection"),
        pytest.param(status(500), "500", id="500"),
        pytest.param(
            JSONResponse({"detail": "no charge with that key"}, status_code=410), "410", id="410"
        ),
        pytest.param(
            JSONResponse({"detail": "no charge with that key"}), "200", id="no charge, but 200"
        ),
        pytest.param(
            JSONResponse(
                {"charge_id": CHARGE_ID, "amount_minor": PRICE, "currency": "INR"}, status_code=202
            ),
            "202",
            id="a charge, but 202",
        ),
        pytest.param(
            JSONResponse({"amount_minor": PRICE, "currency": "INR"}), "200", id="no charge id"
        ),
        pytest.param(
            JSONResponse({"charge_id": "", "amount_minor": PRICE, "currency": "INR"}),
            "200",
            id="an empty charge id",
        ),
        pytest.param(HTMLResponse("<p>ok</p>"), "200", id="not JSON"),
        pytest.param(RedirectResponse("/elsewhere", status_code=302), "302", id="redirect"),
    ],
)
def test_an_unclear_answer_changes_nothing(
    dsn: str,
    observer: Conn,
    provider: Provider,
    caplog: pytest.LogCaptureFixture,
    answer: ASGIApp,
    named: str,
) -> None:
    add_doubt(observer)
    before = rows(observer, EVERYTHING)
    provider.lookups = [answer]

    with client_of(provider.url, read_timeout=0.25) as paystub:
        report = run(dsn, paystub)

    assert report == Report(confirmed=0, released=0, still_in_doubt=1)
    assert rows(observer, EVERYTHING) == before
    assert is_logged(caplog, logging.WARNING, BUYER, named)
    assert asked(provider) == [BUYER]


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(JSONResponse({"detail": "Not Found"}, status_code=404), id="other detail"),
        pytest.param(JSONResponse(None, status_code=404), id="null"),
        pytest.param(JSONResponse(["detail"], status_code=404), id="a list"),
        pytest.param(JSONResponse("no charge with that key", status_code=404), id="only the text"),
        pytest.param(
            JSONResponse({"error": {"detail": "no charge with that key"}}, status_code=404),
            id="deeper down",
        ),
        pytest.param(HTMLResponse("no charge with that key", status_code=404), id="HTML"),
        pytest.param(Response(status_code=404), id="no body"),
        pytest.param(Response(b"\xff\xfe\x00", status_code=404), id="not text"),
    ],
)
def test_a_404_that_is_not_paystubs_own_changes_nothing(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    answer: ASGIApp,
) -> None:
    add_doubt(observer)
    before = rows(observer, EVERYTHING)
    provider.lookups = [answer]

    report = run(dsn, paystub)

    assert report == Report(confirmed=0, released=0, still_in_doubt=1)
    assert rows(observer, EVERYTHING) == before
    assert is_logged(caplog, logging.WARNING, BUYER, "404")
    assert asked(provider) == [BUYER]


def test_a_mistyped_address_releases_nothing(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    add_doubt(observer)
    charge(provider)
    before = rows(observer, EVERYTHING)

    with client_of(f"{provider.url}/v2") as mistyped:
        assert run(dsn, mistyped) == Report(confirmed=0, released=0, still_in_doubt=1)

    assert rows(observer, EVERYTHING) == before
    assert run(dsn, paystub) == Report(confirmed=1, released=0, still_in_doubt=0)


@pytest.mark.parametrize(
    ("amount", "currency"),
    [
        pytest.param(PRICE - 1, "INR", id="less"),
        pytest.param(PRICE + 1, "INR", id="more"),
        pytest.param(PRICE, "USD", id="another currency"),
    ],
)
def test_a_charge_for_another_amount_changes_nothing(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    amount: int,
    currency: str,
) -> None:
    add_doubt(observer)
    before = rows(observer, EVERYTHING)
    charge(provider, amount=amount, currency=currency)

    for _ in range(2):
        caplog.clear()
        assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=1)
        assert rows(observer, EVERYTHING) == before
        assert is_logged(caplog, logging.WARNING, BUYER, "200", CHARGE_ID)

    assert asked(provider) == [BUYER, BUYER]


@pytest.mark.parametrize("age", [pytest.param(EARLY, id="early"), pytest.param(OLD, id="late")])
def test_a_charge_on_record_confirms_without_asking(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, age: timedelta
) -> None:
    hold_id = add_doubt(observer, charge_id=CHARGE_ID, age=age)

    report = run(dsn, paystub)

    assert report == Report(confirmed=1, released=0, still_in_doubt=0)
    assert standings(observer) == {BUYER: CONFIRMED}
    assert hold_row(observer, BUYER)["evidence"] is None
    closed = reconciliation_row(observer, BUYER)
    assert closed["resolution"] == "confirmed"
    assert CHARGE_ID in closed["evidence"]
    assert rows(observer, "SELECT * FROM payments") == [(hold_id, PRICE, CHARGE_ID)]
    assert provider.calls == []


@pytest.mark.parametrize(
    "is_stored", [pytest.param(True, id="stored"), pytest.param(False, id="given up")]
)
def test_a_charge_id_stored_at_the_same_instant_stops_the_release(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    is_stored: bool,
) -> None:
    add_doubt(observer)

    with psycopg.connect(dsn) as late_reply:
        late_reply.execute(STORE_CHARGE, (CHARGE_ID, BUYER))
        running = start(lambda: reconcile(dsn, paystub))
        wait_until_blocked(observer, late_reply, running)
        assert rows(observer, "SELECT hold_id FROM holds FOR UPDATE SKIP LOCKED") == []
        if is_stored:
            late_reply.commit()
        else:
            late_reply.rollback()
        report = running.result(LIMIT)

    assert asked(provider) == [BUYER]
    assert errors_in(caplog) == []
    if is_stored:
        assert report == Report(confirmed=0, released=0, still_in_doubt=1)
        assert standings(observer) == {BUYER: STILL_WITH_CHARGE}
        assert is_logged(caplog, logging.WARNING, BUYER, "404")
        assert run(dsn, paystub) == Report(confirmed=1, released=0, still_in_doubt=0)
        assert asked(provider) == [BUYER]
    else:
        assert report == Report(confirmed=0, released=1, still_in_doubt=0)
        assert standings(observer) == {BUYER: RELEASED}


@pytest.mark.parametrize(
    ("amount", "age"),
    [
        pytest.param(None, OLD, id="no row in payments"),
        pytest.param(PRICE, None, id="no start of the payment"),
    ],
)
@CHARGED_OR_NOT
def test_a_hold_without_a_payment_on_record_stays_in_doubt(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    amount: int | None,
    age: timedelta | None,
    charged: bool,
) -> None:
    add_doubt(observer, BUYER, amount=amount, age=age, open_for=SECOND)
    before = rows(observer, EVERYTHING)
    if charged:
        charge(provider)

    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=1)

    assert rows(observer, EVERYTHING) == before
    assert is_logged(caplog, logging.WARNING, BUYER)
    assert provider.calls == []
    add_doubt(observer, OTHER)
    assert run(dsn, paystub) == Report(confirmed=0, released=1, still_in_doubt=1)
    assert standings(observer) == {BUYER: STILL, OTHER: RELEASED}
    assert asked(provider) == [OTHER]


def test_running_it_twice_changes_nothing_more(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    add_doubt(observer, BUYER)
    add_doubt(observer, OTHER)
    add_doubt(observer, THIRD, age=EARLY)
    charge(provider)
    assert run(dsn, paystub) == Report(confirmed=1, released=1, still_in_doubt=1)
    once = rows(observer, EVERYTHING)
    assert standings(observer) == {BUYER: CONFIRMED, OTHER: RELEASED, THIRD: STILL}
    provider.calls.clear()

    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=1)

    assert rows(observer, EVERYTHING) == once
    assert asked(provider) == [THIRD]


def test_several_copies_at_once_change_nothing_more(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    expected: dict[str, Standing] = {}
    for n in range(40):
        request_id = f"tickets:client-a:{n}"
        add_doubt(observer, request_id)
        expected[request_id] = RELEASED
        if n % 2:
            charge(provider, request_id, f"ch_{n}")
            expected[request_id] = Standing("confirmed", False, f"ch_{n}")
    together = threading.Barrier(4, timeout=LIMIT)

    def copy() -> Report:
        together.wait()
        return reconcile(dsn, paystub)

    copies = [start(copy) for _ in range(4)]
    reports = [running.result(2 * LIMIT) for running in copies]

    assert sum(report.confirmed for report in reports) == 20
    assert sum(report.released for report in reports) == 20
    assert standings(observer) == expected
    assert errors_in(caplog) == []
    asked(provider)
    once = rows(observer, EVERYTHING)
    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=0)
    assert rows(observer, EVERYTHING) == once


@pytest.mark.parametrize("first", ["the release", "the charge", "only the charge id"])
def test_copies_that_disagree_leave_one_outcome_and_the_charge_on_record(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    first: str,
) -> None:
    add_doubt(observer)
    reports: list[Report] = []

    def release_first() -> None:
        reports.append(run(dsn, paystub, limit=3))
        charge(provider)

    def confirm_first() -> None:
        charge(provider)
        reports.append(run(dsn, paystub, limit=3))
        provider.charges.clear()

    def store_the_charge_id() -> None:
        observer.execute(STORE_CHARGE, (CHARGE_ID, BUYER))

    meanwhile = {
        "the release": release_first,
        "the charge": confirm_first,
        "only the charge id": store_the_charge_id,
    }
    provider.during = on_the_first_call(meanwhile[first])

    reports.append(run(dsn, paystub))

    if first == "the release":
        assert reports == [Report(0, 1, 0), Report(0, 0, 0)]
        assert standings(observer) == {BUYER: REFUND_DUE}
        assert is_logged(caplog, logging.ERROR, BUYER, CHARGE_ID)
    elif first == "the charge":
        assert reports == [Report(1, 0, 0), Report(0, 0, 0)]
        assert standings(observer) == {BUYER: CONFIRMED}
        assert errors_in(caplog) == []
    else:
        assert reports == [Report(0, 0, 1)]
        assert standings(observer) == {BUYER: STILL_WITH_CHARGE}
        assert run(dsn, paystub) == Report(1, 0, 0)
        assert standings(observer) == {BUYER: CONFIRMED}
        assert errors_in(caplog) == []


def test_a_charge_id_waits_for_a_release_under_way_and_is_then_a_refund(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_doubt(observer)

    with closed_gate(observer, "holds"):
        releasing = start(lambda: reconcile(dsn, paystub))
        session = session_at_the_gate(observer, releasing.done)
        charge(provider)
        charging = start(lambda: reconcile(dsn, paystub))
        wait_until_blocked_by(observer, session, charging)
        assert standings(observer) == {BUYER: STILL}

    assert releasing.result(LIMIT) == Report(confirmed=0, released=1, still_in_doubt=0)
    assert charging.result(LIMIT) == Report(confirmed=0, released=0, still_in_doubt=0)
    assert standings(observer) == {BUYER: REFUND_DUE}
    assert is_logged(caplog, logging.ERROR, BUYER, CHARGE_ID)


def test_a_charge_found_for_a_released_hold_is_kept_on_record_and_logged(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    add_doubt(observer)
    charge(provider)
    left_by_the_other = []

    def release_by_hand() -> None:
        observer.execute(SETTLE_AS_NOT_CHARGED, (BUYER,))
        left_by_the_other.append(hold_row(observer, BUYER))
        left_by_the_other.append(reconciliation_row(observer, BUYER))

    provider.during = on_the_first_call(release_by_hand)

    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=0)

    assert standings(observer) == {BUYER: REFUND_DUE}
    assert [hold_row(observer, BUYER), reconciliation_row(observer, BUYER)] == left_by_the_other
    assert is_logged(caplog, logging.ERROR, BUYER, CHARGE_ID)
    before = rows(observer, EVERYTHING)
    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=0)
    assert rows(observer, EVERYTHING) == before
    assert asked(provider) == [BUYER]


@pytest.mark.parametrize(
    ("is_confirmed", "is_found"),
    [
        pytest.param(True, True, id="confirmed by a late reply"),
        pytest.param(True, False, id="confirmed, but PayStub forgot the charge"),
        pytest.param(False, False, id="released by hand"),
    ],
)
def test_a_hold_that_somebody_else_settles_during_the_question_is_left_alone(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    is_confirmed: bool,
    is_found: bool,
) -> None:
    add_doubt(observer)
    left_by_the_other = []

    def settle() -> None:
        if is_confirmed:
            observer.execute(STORE_CHARGE, (CHARGE_ID, BUYER))
            confirm(observer, BUYER)
        else:
            observer.execute(SETTLE_AS_NOT_CHARGED, (BUYER,))
        left_by_the_other.append(rows(observer, EVERYTHING))
        if is_found:
            charge(provider)

    provider.during = on_the_first_call(settle)

    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=0)

    assert [rows(observer, EVERYTHING)] == left_by_the_other
    assert standings(observer) == {BUYER: CONFIRMED if is_confirmed else RELEASED}
    assert errors_in(caplog) == []


@pytest.mark.parametrize(
    "stored", [pytest.param("ch_1", id="another"), pytest.param(CHARGE_ID, id="the same")]
)
def test_a_charge_id_on_record_is_never_replaced(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    stored: str,
) -> None:
    add_doubt(observer)
    charge(provider)
    provider.during = on_the_first_call(lambda: observer.execute(STORE_CHARGE, (stored, BUYER)))

    report = run(dsn, paystub)

    if stored == CHARGE_ID:
        assert report == Report(confirmed=1, released=0, still_in_doubt=0)
        assert standings(observer) == {BUYER: CONFIRMED}
        assert errors_in(caplog) == []
    else:
        assert report == Report(confirmed=0, released=0, still_in_doubt=1)
        assert standings(observer) == {BUYER: Standing("in_doubt", True, stored)}
        assert is_logged(caplog, logging.ERROR, BUYER, stored, CHARGE_ID)


@CHARGED_OR_NOT
def test_only_holds_in_doubt_are_settled(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, charged: bool
) -> None:
    event_id = add_event(observer, 12)
    for state in ("held", "confirmed", "released"):
        for started in (False, True):
            for lease in (LEASE, ENDED):
                request_id = f"{state}, {started=}, {'over' if lease == ENDED else 'running'}"
                add_hold(observer, event_id, request_id, state=state, started=started, lease=lease)
                if started and state != "held":
                    open_reconciliation(observer, request_id)
    observer.execute("UPDATE holds SET payment_started_at = payment_started_at - interval '1 day'")
    observer.execute(
        "UPDATE reconciliations r SET resolved_at = clock_timestamp(), resolution = h.state,"
        " evidence = 'by hand' FROM holds h WHERE h.hold_id = r.hold_id"
    )
    observer.execute("INSERT INTO payments (hold_id, amount_minor) SELECT hold_id, 100 FROM holds")
    observer.execute(
        "UPDATE payments SET charge_id = 'ch_1' FROM holds h"
        " WHERE h.hold_id = payments.hold_id AND h.expires_at < clock_timestamp()"
    )
    others = standings(observer)
    assert len(others) == 12
    before = rows(observer, EVERYTHING)
    if charged:
        for request_id in others:
            charge(provider, request_id, amount=100)
        charge(provider)

    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=0)
    assert rows(observer, EVERYTHING) == before
    assert provider.calls == []

    add_doubt(observer)
    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)
    assert standings(observer) == {**others, BUYER: CONFIRMED if charged else RELEASED}
    assert set(before) <= set(rows(observer, EVERYTHING))
    assert asked(provider) == [BUYER]


@pytest.mark.parametrize("place", ["holds", "reconciliations"])
@CHARGED_OR_NOT
def test_nobody_sees_a_settled_hold_with_an_open_reconciliation(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    place: str,
    charged: bool,
) -> None:
    add_doubt(observer)
    if charged:
        charge(provider)

    with closed_gate(observer, place):
        running = start(lambda: reconcile(dsn, paystub))
        session_at_the_gate(observer, running.done)
        seen = rows(observer, OUT_OF_STEP), standings(observer)

    assert seen == ([], {BUYER: STILL_WITH_CHARGE if charged else STILL})
    assert running.result(LIMIT) == Report(int(charged), int(not charged), 0)
    assert standings(observer) == {BUYER: CONFIRMED if charged else RELEASED}


@CHARGED_OR_NOT
def test_the_charge_id_is_committed_first_and_the_rest_is_one_statement(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, charged: bool
) -> None:
    add_doubt(observer)
    if charged:
        charge(provider)
    observer.execute(NOTE_EVERY_CHANGE)

    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)

    noted = rows(observer, "SELECT place, transaction, query FROM noted ORDER BY n")
    settling = noted[1:] if charged else noted
    assert sorted(place for place, _, _ in settling) == ["holds", "reconciliations"]
    assert len({(transaction, query) for _, transaction, query in settling}) == 1
    if charged:
        assert noted[0][0] == "payments"
        assert noted[0][1] != settling[0][1]


def test_no_transaction_is_open_while_paystub_is_asked(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    for n, request_id in enumerate(["charged", "not charged", "early", "last"]):
        age = EARLY if request_id == "early" else OLD
        add_doubt(observer, request_id, age=age, open_for=timedelta(minutes=9 - n))
    charge(provider, "charged")
    seen: list[set[tuple[object, ...]]] = []
    provider.during = lambda method: seen.append(set(rows(observer, SESSIONS)))

    assert run(dsn, paystub) == Report(confirmed=1, released=2, still_in_doubt=1)

    assert asked(provider) == ["charged", "not charged", "early", "last"]
    assert len(seen) == 4
    assert all(sessions <= {("idle", False, 0)} for sessions in seen)


@pytest.mark.parametrize(
    "lock",
    [
        pytest.param("SELECT 1 FROM holds WHERE request_id = %s FOR UPDATE", id="locked"),
        pytest.param("UPDATE holds SET quantity = 1 WHERE request_id = %s", id="being changed"),
    ],
)
def test_a_locked_hold_is_left_for_the_next_run(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    lock: LiteralString,
) -> None:
    add_doubt(observer, BUYER, open_for=SECOND)
    add_doubt(observer, OTHER)

    with psycopg.connect(dsn) as rival:
        rival.execute(lock, (BUYER,))
        report = run(dsn, paystub, limit=1.8)
        assert standings(observer) == {BUYER: STILL, OTHER: RELEASED}

    assert report == Report(confirmed=0, released=1, still_in_doubt=1)
    assert is_logged(caplog, logging.WARNING, BUYER, "404")
    assert errors_in(caplog) == []
    assert run(dsn, paystub) == Report(confirmed=0, released=1, still_in_doubt=0)
    assert standings(observer) == {BUYER: RELEASED, OTHER: RELEASED}


@pytest.mark.parametrize(
    "on_record", [pytest.param(False, id="found now"), pytest.param(True, id="on record")]
)
def test_a_charge_found_for_a_locked_hold_is_stored_and_logged(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    on_record: bool,
) -> None:
    add_doubt(observer, BUYER, charge_id=CHARGE_ID if on_record else None, open_for=SECOND)
    add_doubt(observer, OTHER)
    charge(provider)

    with psycopg.connect(dsn) as rival:
        rival.execute("SELECT 1 FROM holds WHERE request_id = %s FOR UPDATE", (BUYER,))
        report = run(dsn, paystub, limit=1.8)
        assert standings(observer) == {BUYER: STILL_WITH_CHARGE, OTHER: RELEASED}

    assert report == Report(confirmed=0, released=1, still_in_doubt=1)
    assert is_logged(caplog, logging.WARNING, BUYER, CHARGE_ID)
    assert errors_in(caplog) == []
    calls = list(provider.calls)
    assert run(dsn, paystub) == Report(confirmed=1, released=0, still_in_doubt=0)
    assert standings(observer) == {BUYER: CONFIRMED, OTHER: RELEASED}
    assert provider.calls == calls


@pytest.mark.parametrize(
    ("charge_id", "is_refused"),
    [
        pytest.param(CHARGE_ID, True, id="refused by the database"),
        pytest.param(f"{CHARGE_ID}\0", False, id="not a text for the database"),
    ],
)
def test_a_charge_id_that_cannot_be_stored_is_logged_and_nothing_is_confirmed(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    charge_id: str,
    is_refused: bool,
) -> None:
    add_doubt(observer, BUYER, open_for=SECOND)
    add_doubt(observer, OTHER)
    charge(provider, charge_id=charge_id)
    if is_refused:
        observer.execute(FAIL)
        observer.execute(FAIL_AT_THE_CHARGE_ID)

    assert run(dsn, paystub) == Report(confirmed=0, released=1, still_in_doubt=1)

    assert standings(observer) == {BUYER: STILL, OTHER: RELEASED}
    assert is_logged(caplog, logging.ERROR, BUYER, CHARGE_ID)
    observer.execute(MEND)
    charge(provider)
    assert run(dsn, paystub) == Report(confirmed=1, released=0, still_in_doubt=0)
    assert standings(observer) == {BUYER: CONFIRMED, OTHER: RELEASED}


@pytest.mark.parametrize(
    ("charged", "named"),
    [
        pytest.param(True, CHARGE_ID, id="a charge id to store"),
        pytest.param(False, "LockNotAvailable", id="a release"),
    ],
)
def test_a_lock_on_the_payment_does_not_stop_the_run(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    charged: bool,
    named: str,
) -> None:
    locked = add_doubt(observer, BUYER, open_for=SECOND)
    add_doubt(observer, OTHER)
    if charged:
        charge(provider)

    with psycopg.connect(dsn) as rival:
        rival.execute("SELECT 1 FROM payments WHERE hold_id = %s FOR UPDATE", (locked,))
        report = run(dsn, paystub, limit=5)
        assert standings(observer) == {BUYER: STILL, OTHER: RELEASED}

    assert report == Report(confirmed=0, released=1, still_in_doubt=1)
    assert is_logged(caplog, logging.ERROR, BUYER, named)
    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)
    assert standings(observer) == {BUYER: CONFIRMED if charged else RELEASED, OTHER: RELEASED}


@pytest.mark.parametrize(
    ("place", "charged", "left"),
    [
        pytest.param("payments", True, STILL, id="storing the charge id"),
        pytest.param("holds", True, STILL_WITH_CHARGE, id="confirming"),
        pytest.param("holds", False, STILL, id="releasing"),
    ],
)
def test_a_lost_connection_ends_the_run_with_the_error(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    place: str,
    charged: bool,
    left: Standing,
) -> None:
    add_doubt(observer, BUYER, open_for=SECOND)
    add_doubt(observer, OTHER)
    if charged:
        charge(provider)

    with closed_gate(observer, place):
        running = start(lambda: reconcile(dsn, paystub))
        session = session_at_the_gate(observer, running.done)
        observer.execute("SELECT pg_terminate_backend(%s, 5000)", (session,))
        with pytest.raises(psycopg.OperationalError):
            running.result(LIMIT)

    assert asked(provider) == [BUYER]
    assert standings(observer) == {BUYER: left, OTHER: STILL}
    if place == "payments":
        assert is_logged(caplog, logging.ERROR, BUYER, CHARGE_ID)
    assert run(dsn, paystub) == Report(int(charged), 1 + int(not charged), 0)
    assert standings(observer) == {BUYER: CONFIRMED if charged else RELEASED, OTHER: RELEASED}


@pytest.mark.parametrize("isolation", ["repeatable read", "serializable"])
@CHARGED_OR_NOT
def test_a_run_works_whatever_the_default_isolation_level(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    isolation: str,
    charged: bool,
) -> None:
    hold_id = add_doubt(observer)
    if charged:
        charge(provider)
    escaped = isolation.replace(" ", "\\ ")
    strict = with_options(dsn, f"-c default_transaction_isolation={escaped}")
    with psycopg.connect(strict, autocommit=True) as conn:
        assert conn.execute("SHOW transaction_isolation").fetchone() == (isolation,)

    with psycopg.connect(dsn) as rival:
        rival.execute(
            "UPDATE payments SET amount_minor = amount_minor WHERE hold_id = %s", (hold_id,)
        )
        running = start(lambda: reconcile(strict, paystub))
        wait_until_blocked(observer, rival, running)
        rival.commit()
        report = running.result(LIMIT)

    assert report == Report(int(charged), int(not charged), 0)
    assert standings(observer) == {BUYER: CONFIRMED if charged else RELEASED}
    assert errors_in(caplog) == []


@pytest.mark.parametrize(
    ("fail", "refuse", "error"),
    [
        pytest.param(FAIL, REFUSE_AT_THE_HOLD, "RaiseException: broken on purpose", id="the hold"),
        pytest.param(
            FAIL,
            REFUSE_AT_THE_RECONCILIATION,
            "RaiseException: broken on purpose",
            id="the reconciliation",
        ),
        pytest.param(
            FAIL, REFUSE_AT_THE_COMMIT, "RaiseException: broken on purpose", id="the commit"
        ),
        pytest.param(
            FAIL_FOR_WANT_OF_SPACE, REFUSE_AT_THE_HOLD, "DiskFull: no space left", id="a full disk"
        ),
        pytest.param(
            FAIL,
            REFUSE_WITH_THE_ROW_IN_THE_DETAIL,
            'CheckViolation: new row for relation "holds" violates check constraint',
            id="a constraint",
        ),
    ],
)
@CHARGED_OR_NOT
def test_a_hold_that_cannot_be_written_does_not_block_the_others(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    fail: LiteralString,
    refuse: LiteralString,
    error: str,
    charged: bool,
) -> None:
    for n, request_id in enumerate([BUYER, OTHER, THIRD]):
        add_doubt(observer, request_id, open_for=timedelta(minutes=9 - n))
        if charged:
            charge(provider, request_id)
    settled = CONFIRMED if charged else RELEASED
    observer.execute(fail)
    observer.execute(refuse)

    assert run(dsn, paystub) == Report(2 * int(charged), 2 * int(not charged), 1)

    left = STILL_WITH_CHARGE if charged else STILL
    assert standings(observer) == {BUYER: settled, OTHER: left, THIRD: settled}
    assert is_logged(caplog, logging.ERROR, OTHER, error)
    assert "Failing row" not in caplog.text
    assert asked(provider) == [BUYER, OTHER, THIRD]
    observer.execute(MEND)
    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)
    assert standings(observer) == dict.fromkeys([BUYER, OTHER, THIRD], settled)


@pytest.mark.parametrize(
    ("place", "charged"),
    [
        pytest.param(None, True, id="asking PayStub"),
        pytest.param("payments", True, id="storing the charge id"),
        pytest.param("holds", True, id="confirming"),
        pytest.param("holds", False, id="releasing"),
        pytest.param("reconciliations", True, id="closing the reconciliation"),
    ],
)
def test_a_run_that_dies_loses_nothing(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    place: str | None,
    charged: bool,
) -> None:
    for request_id in (BUYER, OTHER):
        add_doubt(observer, request_id)
        if charged:
            charge(provider, request_id)
    arrived, go_on = threading.Event(), threading.Event()

    def hold_the_answer() -> None:
        arrived.set()
        go_on.wait(timeout=3)

    command = [sys.executable, "-c", RECONCILE_IN_A_PROCESS, dsn, provider.url]
    with subprocess.Popen(command, stderr=subprocess.DEVNULL) as process:
        try:
            if place is None:
                provider.during = on_the_first_call(hold_the_answer)
                assert arrived.wait(timeout=LIMIT), "PayStub was not asked"
                process.kill()
            else:
                with closed_gate(observer, place):
                    session = session_at_the_gate(observer, lambda: process.poll() is not None)
                    process.kill()
                    assert process.wait(timeout=LIMIT) != 0
                wait_for(
                    lambda: True if session_state(observer, session) == "gone" else None,
                    "the end of the session of the dead run",
                )
        finally:
            go_on.set()
            process.kill()

    settled = CONFIRMED if charged else RELEASED
    allowed = {STILL, STILL_WITH_CHARGE, settled} if charged else {STILL, settled}
    left_behind = standings(observer)
    assert set(left_behind.values()) <= allowed
    assert left_behind[OTHER] == STILL
    assert rows(observer, OUT_OF_STEP) == []
    todo = sum(standing.is_open for standing in left_behind.values())
    assert run(dsn, paystub) == Report(todo * int(charged), todo * int(not charged), 0)
    assert standings(observer) == {BUYER: settled, OTHER: settled}


@CHARGED_OR_NOT
def test_a_repeat_of_the_purchase_gets_the_final_answer(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    office: BoxOffice,
    charged: bool,
) -> None:
    event_id = add_event(observer, 1)
    provider.posts = [status(504)] * 3
    client = office.open()
    first = buy(client, event_id)
    assert (first.status_code, first.json()["state"]) == (202, "held")
    observer.execute(END_LEASE, (BUYER,))
    observer.execute("UPDATE holds SET payment_started_at = payment_started_at - interval '1 hour'")
    assert [one.state for one in start(lambda: sweep(observer)).result(LIMIT)] == ["in_doubt"]
    assert buy(client, event_id).json()["state"] == "in_doubt"
    if charged:
        charge(provider)
    provider.calls.clear()

    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)

    before = rows(observer, EVERYTHING)
    final = buy(client, event_id)
    assert final.status_code == (201 if charged else 402)
    assert final.json() == {**first.json(), "state": "confirmed" if charged else "released"}
    assert buy(client, event_id).content == final.content
    assert rows(observer, EVERYTHING) == before
    assert asked(provider) == [BUYER]


@CHARGED_OR_NOT
def test_a_released_ticket_can_be_bought_again(
    dsn: str,
    observer: Conn,
    provider: Provider,
    paystub: httpx.Client,
    office: BoxOffice,
    charged: bool,
) -> None:
    add_doubt(observer)
    last_ticket = hold_row(observer, BUYER)["event_id"]
    if charged:
        charge(provider)
    client = office.open()
    assert_refused(buy(client, last_ticket, token="token-b"), 409, "NOT_ENOUGH_TICKETS")

    assert run(dsn, paystub) == Report(int(charged), int(not charged), 0)

    second = buy(client, last_ticket, token="token-b")
    if charged:
        assert_refused(second, 409, "NOT_ENOUGH_TICKETS")
        assert standings(observer) == {BUYER: CONFIRMED}
    else:
        assert (second.status_code, second.json()["state"]) == (201, "confirmed")
        assert standings(observer)[BUYER] == RELEASED


@pytest.mark.parametrize(
    "request_id",
    [
        pytest.param("tickets:client-a:Az09_.-~%3A%2F%3F%23%25%2B", id="key"),
        pytest.param("tickets:north%3A7%2F%C3%A9:cart%3A1", id="client id"),
        pytest.param("tickets:client-a:" + "%25" * 200, id="longest key"),
        pytest.param("tickets:a?b=c&d#e+f é%", id="not encoded before"),
    ],
)
def test_a_request_id_with_url_characters_is_found(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, request_id: str
) -> None:
    add_doubt(observer, request_id)
    charge(provider, request_id)

    assert run(dsn, paystub) == Report(confirmed=1, released=0, still_in_doubt=0)

    assert standings(observer) == {request_id: CONFIRMED}
    assert asked(provider) == [request_id]


def test_a_run_never_charges(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client
) -> None:
    add_doubt(observer, "charged")
    add_doubt(observer, "not charged")
    add_doubt(observer, "early", age=EARLY)
    add_doubt(observer, "another amount", amount=1)
    add_doubt(observer, "on record", charge_id="ch_7")
    add_doubt(observer, "no payment", amount=None)
    charge(provider, "charged")
    charge(provider, "another amount", "ch_882")
    charges = dict(provider.charges)

    assert run(dsn, paystub) == Report(confirmed=2, released=1, still_in_doubt=3)
    assert run(dsn, paystub) == Report(confirmed=0, released=0, still_in_doubt=3)

    assert {method for method, _ in provider.calls} == {"GET"}
    assert provider.bodies == []
    assert provider.charges == charges


def test_open_longer_than_lists_the_old_ones_oldest_first(dsn: str, observer: Conn) -> None:
    ages = {
        "second": 2 * OLD,
        "third": 2 * OLD,
        "fourth": OLD + MICROSECOND,
        "exactly": OLD,
        "younger": OLD - MICROSECOND,
        "new": timedelta(0),
        "first": 3 * OLD,
        "settled": 4 * OLD,
    }
    ids = {
        request_id: add_doubt(observer, request_id, open_for=age, now=NOW)
        for request_id, age in ages.items()
    }
    observer.execute("UPDATE reconciliations SET reason = 'moved' WHERE request_id = 'second'")
    observer.execute(SETTLE_AS_NOT_CHARGED, ("settled",))
    set_clock(observer, NOW)
    before = rows(observer, EVERYTHING)

    def listed(conn: Conn, age: timedelta) -> list[OpenReconciliation]:
        return start(lambda: open_longer_than(conn, age)).result(LIMIT)

    with psycopg.connect(own_functions_first(dsn), autocommit=True) as conn:
        found = listed(conn, OLD)
        assert found == [
            OpenReconciliation(
                hold_id=ids[request_id],
                request_id=request_id,
                reason=reason,
                opened_at=NOW - ages[request_id],
            )
            for request_id, reason in [
                ("first", "lease expired with payment outcome unknown"),
                ("second", "moved"),
                ("third", "lease expired with payment outcome unknown"),
                ("fourth", "lease expired with payment outcome unknown"),
            ]
        ]
        everything_but_new = ["first", "second", "third", "fourth", "exactly", "younger"]
        assert [one.request_id for one in listed(conn, timedelta(0))] == everything_but_new
        assert listed(conn, 3 * OLD) == []
        assert conn.info.transaction_status == TransactionStatus.IDLE

    assert rows(observer, EVERYTHING) == before


def test_open_longer_than_uses_a_connection_with_a_transaction_open(
    dsn: str, observer: Conn
) -> None:
    add_doubt(observer, BUYER, open_for=2 * OLD)
    before = rows(observer, EVERYTHING)

    with psycopg.connect(dsn) as conn:
        add_doubt(conn, OTHER, open_for=3 * OLD)
        found = start(lambda: open_longer_than(conn, OLD)).result(LIMIT)
        assert [one.request_id for one in found] == [OTHER, BUYER]
        assert conn.info.transaction_status == TransactionStatus.INTRANS
        assert rows(observer, EVERYTHING) == before
        conn.rollback()

    assert rows(observer, EVERYTHING) == before


@pytest.mark.parametrize("target", ["the database", "nowhere"])
def test_invalid_settings_are_refused(
    dsn: str, observer: Conn, provider: Provider, paystub: httpx.Client, target: str
) -> None:
    add_doubt(observer)
    before = rows(observer, EVERYTHING)
    where = dsn if target == "the database" else UNREACHABLE

    for missing in ("connect", "read", "write", "pool"):
        limits = {"connect": 5.0, "read": 5.0, "write": 5.0, "pool": 5.0, missing: None}
        with (
            httpx.Client(
                base_url=provider.url,
                timeout=httpx.Timeout(**limits),
                trust_env=False,
                verify=False,
            ) as unlimited,
            pytest.raises(ValueError),
        ):
            run(where, unlimited)
    for negative in (-MICROSECOND, -OLD):
        with pytest.raises(ValueError):
            run(where, paystub, no_charge_after=negative)
    with psycopg.connect(dsn) as conn:
        if target == "nowhere":
            conn.close()
        for negative in (-MICROSECOND, -OLD):
            with pytest.raises(ValueError):
                start(partial(open_longer_than, conn, negative)).result(LIMIT)
        if target == "the database":
            assert conn.info.transaction_status == TransactionStatus.IDLE

    assert provider.calls == []
    assert rows(observer, EVERYTHING) == before
