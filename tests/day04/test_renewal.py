"""A4.7: a lease can be extended while it runs, three times at most."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import errors

from tests.day02.racing import release_together
from tests.day04.test_holds import (
    ENDED,
    LEASE,
    add_event,
    add_hold,
    attempt,
    call_behind,
    database_time,
    hold_row,
    stop_clock,
    tables,
)
from tests.day04.test_reconciler import set_clock
from tests.day04.test_sweeper import own_functions_first
from training.day02.transactions import Conn
from training.day04.holds import (
    MAX_RENEWALS,
    RENEWAL,
    IllegalTransition,
    PaymentAlreadyStarted,
    RenewalsUsedUp,
    renew,
    reserve,
)
from training.day04.sweeper import sweep

MICROSECOND = timedelta(microseconds=1)
ALMOST_OVER = timedelta(seconds=30)


def test_a_running_lease_is_extended_from_now_on(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", lease=ALMOST_OVER)
    before = hold_row(observer, "r")

    asked_at = database_time(observer)
    expires_at = renew(conn, "r")

    assert asked_at + RENEWAL <= expires_at <= database_time(observer) + RENEWAL
    assert hold_row(observer, "r") == {**before, "expires_at": expires_at, "renewals": 1}


def test_a_renewal_never_shortens_a_lease(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", lease=timedelta(hours=1))
    before = hold_row(observer, "r")["expires_at"]

    assert renew(conn, "r") == before
    assert hold_row(observer, "r")["expires_at"] == before


@pytest.mark.parametrize(("microseconds", "allowed"), [(-1, True), (0, False), (1, False)])
def test_an_expired_lease_cannot_be_renewed(
    conn: Conn, observer: Conn, microseconds: int, allowed: bool
) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    moment = hold_row(observer, "r")["expires_at"] + microseconds * MICROSECOND
    stop_clock(observer, conn, moment)
    before = tables(observer)

    if allowed:
        assert renew(conn, "r") == moment + RENEWAL
    else:
        with pytest.raises(IllegalTransition, match="the lease has ended"):
            renew(conn, "r")
        assert tables(observer) == before


def test_a_fourth_renewal_is_refused(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    for _ in range(MAX_RENEWALS):
        renew(conn, "r")
    before = tables(observer)

    with pytest.raises(RenewalsUsedUp):
        renew(conn, "r")

    assert MAX_RENEWALS == 3
    assert tables(observer) == before


def test_of_ten_renewals_at_once_three_succeed(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")

    results = release_together(dsn, 10, lambda conn, n: attempt(lambda: renew(conn, "r")))

    assert sum(isinstance(result, datetime) for result in results) == 3
    assert sum(isinstance(result, RenewalsUsedUp) for result in results) == 7
    assert hold_row(observer, "r")["renewals"] == 3


def test_the_longest_life_of_a_hold_is_its_lease_and_three_renewals(
    dsn: str, observer: Conn
) -> None:
    event_id = add_event(observer, 1)
    reserved_at = datetime(2031, 5, 6, 7, 8, 9, tzinfo=UTC)
    longest = LEASE + MAX_RENEWALS * RENEWAL
    set_clock(observer, reserved_at)

    with psycopg.connect(own_functions_first(dsn), autocommit=True) as conn:
        expires_at = reserve(conn, event_id, "r", 1, LEASE).expires_at
        for _ in range(MAX_RENEWALS):
            set_clock(observer, expires_at - MICROSECOND)
            expires_at = renew(conn, "r")
        assert expires_at == reserved_at + longest - MAX_RENEWALS * MICROSECOND

        set_clock(observer, expires_at - MICROSECOND)
        with pytest.raises(RenewalsUsedUp):
            renew(conn, "r")
        observer.execute(
            "CREATE FUNCTION now() RETURNS timestamptz LANGUAGE sql AS 'SELECT clock_timestamp()'"
        )
        assert sweep(conn) == []
        set_clock(observer, reserved_at + longest)
        assert [swept.state for swept in sweep(conn)] == ["released"]


@pytest.mark.parametrize("lease", [LEASE, ENDED])
@pytest.mark.parametrize("state", ["confirmed", "released", "in_doubt"])
def test_only_a_held_hold_can_be_renewed(
    conn: Conn, observer: Conn, state: str, lease: timedelta
) -> None:
    add_hold(observer, add_event(observer, 1), "r", state=state, lease=lease)
    before = tables(observer)

    with pytest.raises(IllegalTransition, match=state):
        renew(conn, "r")

    assert tables(observer) == before


def test_a_hold_that_is_being_paid_for_cannot_be_renewed(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r", started=True)
    before = tables(observer)

    with pytest.raises(PaymentAlreadyStarted):
        renew(conn, "r")

    assert tables(observer) == before


def test_a_renewal_that_waited_for_a_sweep_is_refused(dsn: str, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    with psycopg.connect(dsn) as sweeper:
        sweeper.execute("UPDATE holds SET state = 'released', resolved_at = clock_timestamp()")
        _, result = call_behind(dsn, observer, sweeper, lambda conn: renew(conn, "r"))

    assert isinstance(result, IllegalTransition)
    row = hold_row(observer, "r")
    assert (row["state"], row["renewals"]) == ("released", 0)


def test_the_database_refuses_a_fourth_renewal_too(observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")

    with pytest.raises(errors.CheckViolation) as refused:
        observer.execute("UPDATE holds SET renewals = 4")

    assert refused.value.diag.constraint_name == "renewed_at_most_three_times"


def test_an_unknown_request_and_an_open_transaction_are_refused(conn: Conn, observer: Conn) -> None:
    add_hold(observer, add_event(observer, 1), "r")
    before = tables(observer)

    with pytest.raises(LookupError):
        renew(conn, "unknown")
    conn.execute("SELECT 1")
    with pytest.raises(RuntimeError):
        renew(conn, "r")

    conn.rollback()
    assert tables(observer) == before
