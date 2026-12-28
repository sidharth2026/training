"""A4.5 and A4.7: random sequences of operations against the hold service in PostgreSQL."""

from contextlib import suppress
from datetime import timedelta
from typing import LiteralString

import httpx
import psycopg
import pytest
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    MultipleResults,
    RuleBasedStateMachine,
    initialize,
    invariant,
    multiple,
    precondition,
    rule,
    run_state_machine_as_test,
)

from training.day02.transactions import Conn
from training.day04 import sweeper
from training.day04.holds import (
    MAX_RENEWALS,
    RENEWAL,
    IllegalTransition,
    InsufficientCapacity,
    RequestMismatch,
    confirm,
    release,
    renew,
    reserve,
    start_payment,
)
from training.day04.reconciler import reconcile

CAPACITY = 5
LEASE = timedelta(minutes=5)
LONGEST_LIFE = LEASE + MAX_RENEWALS * RENEWAL + timedelta(seconds=1)
PRICE = 100
REFUSED = "the provider refused the payment"

QUANTITIES = st.integers(1, CAPACITY)
SEQUENCES = settings(
    max_examples=200,
    stateful_step_count=15,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
UNTIL_FOUND = settings(SEQUENCES, max_examples=1000, database=None, phases=[Phase.generate])

EMPTY_THE_TABLES: list[LiteralString] = [
    "DELETE FROM final_states",
    "DELETE FROM reconciliations",
    "DELETE FROM payments",
    "DELETE FROM holds",
    "DELETE FROM events",
]
BROKEN_INVARIANTS: LiteralString = """
WITH remembered AS (
    INSERT INTO final_states
    SELECT hold_id, state FROM holds WHERE state IN ('confirmed', 'released')
    ON CONFLICT DO NOTHING
)
SELECT '1: more than the capacity', min(h.request_id)
  FROM events e JOIN holds h USING (event_id)
 WHERE h.state <> 'released'
 GROUP BY e.event_id HAVING sum(h.quantity) > e.capacity
UNION ALL
SELECT '3: left a final state', h.request_id
  FROM final_states f JOIN holds h USING (hold_id)
 WHERE h.state <> f.state
UNION ALL
SELECT '4: started payment released without evidence', request_id
  FROM holds
 WHERE state = 'released' AND payment_started_at IS NOT NULL
   AND (evidence IS NULL
        OR (evidence <> %s AND evidence NOT LIKE 'PayStub answered 404%%'))
UNION ALL
SELECT '5: doubt and open reconciliation do not match', coalesce(h.request_id, 'no hold')
  FROM holds h
  FULL JOIN (SELECT hold_id FROM reconciliations WHERE resolved_at IS NULL) r USING (hold_id)
 WHERE (h.state = 'in_doubt') IS DISTINCT FROM (r.hold_id IS NOT NULL)
UNION ALL
SELECT 'the bound: lives longer than a lease and three renewals', request_id
  FROM holds
 WHERE expires_at > created_at + %s
"""
STARTED = "h.payment_started_at IS NULL"
PLANTED = [
    pytest.param(STARTED, "true", id="releases on the clock"),
    pytest.param("WHERE state = 'in_doubt'\n", "WHERE false\n", id="opens no reconciliation"),
    pytest.param("state = 'held'", "state IN ('held', 'confirmed')", id="sweeps confirmed holds"),
]


def paystub(*, charged: bool) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        if charged:
            charge = {"charge_id": "ch_1", "amount_minor": PRICE, "currency": "INR"}
            return httpx.Response(200, json=charge)
        return httpx.Response(404, json={"detail": "no charge with that key"})

    return httpx.Client(base_url="http://paystub", transport=httpx.MockTransport(answer), timeout=5)


class HoldServiceMachine(RuleBasedStateMachine):
    requests: Bundle[str] = Bundle("requests")

    def __init__(self, dsn: str, conn: Conn) -> None:
        super().__init__()
        self.dsn = dsn
        self.conn = conn
        for statement in EMPTY_THE_TABLES:
            conn.execute(statement)
        event = conn.execute(
            "INSERT INTO events (name, capacity) VALUES ('concert', %s) RETURNING event_id",
            (CAPACITY,),
        ).fetchone()
        assert event is not None
        self.event_id: int = event[0]

    def somebody_is_in_doubt(self) -> bool:
        found = self.conn.execute("SELECT 1 FROM holds WHERE state = 'in_doubt' LIMIT 1")
        return found.fetchone() is not None

    @initialize(target=requests, quantity=QUANTITIES, paying=st.booleans())
    def first_hold(self, quantity: int, paying: bool) -> str:
        reserve(self.conn, self.event_id, "a", quantity, LEASE)
        if paying:
            self.start_payment("a")
        return "a"

    @rule(target=requests, request_id=st.sampled_from("abcd"), quantity=QUANTITIES)
    def reserve(self, request_id: str, quantity: int) -> str | MultipleResults[str]:
        try:
            reserve(self.conn, self.event_id, request_id, quantity, LEASE)
        except (InsufficientCapacity, RequestMismatch):
            return multiple()
        return request_id

    @rule(request_id=requests)
    def start_payment(self, request_id: str) -> None:
        self.conn.execute(
            "INSERT INTO payments (hold_id, amount_minor)"
            " SELECT hold_id, %s FROM holds WHERE request_id = %s ON CONFLICT DO NOTHING",
            (PRICE, request_id),
        )
        with suppress(IllegalTransition):
            start_payment(self.conn, request_id)

    @rule(request_id=requests)
    def renew(self, request_id: str) -> None:
        lease = self.conn.execute(
            "SELECT expires_at <= clock_timestamp() FROM holds WHERE request_id = %s", (request_id,)
        ).fetchone()
        with suppress(IllegalTransition):
            renew(self.conn, request_id)
            assert lease == (False,), f"{request_id}: renewed after its lease had ended"

    @rule(request_id=requests)
    def confirm(self, request_id: str) -> None:
        with suppress(IllegalTransition):
            confirm(self.conn, request_id)

    @rule(request_id=requests, evidence=st.sampled_from([None, REFUSED]))
    def release(self, request_id: str, evidence: str | None) -> None:
        with suppress(IllegalTransition):
            release(self.conn, request_id, evidence=evidence)

    @rule(minutes=st.sampled_from([1, 4, 5, 10]), swept=st.booleans())
    def time_passes(self, minutes: int, swept: bool) -> None:
        self.conn.execute(
            "UPDATE holds SET created_at = created_at - %(time)s,"
            " expires_at = expires_at - %(time)s,"
            " payment_started_at = payment_started_at - %(time)s",
            {"time": timedelta(minutes=minutes)},
        )
        if swept:
            sweeper.sweep(self.conn)

    @precondition(lambda self: self.somebody_is_in_doubt())
    @rule(charged=st.booleans())
    def reconcile(self, charged: bool) -> None:
        with paystub(charged=charged) as client:
            reconcile(self.dsn, client)

    @invariant()
    def no_invariant_is_broken(self) -> None:
        broken = self.conn.execute(BROKEN_INVARIANTS, (REFUSED, LONGEST_LIFE)).fetchall()
        assert not broken, broken


def run_machine(dsn: str, conn: Conn, how: settings) -> None:
    class Connected(HoldServiceMachine):
        def __init__(self) -> None:
            super().__init__(dsn, conn)

    run_state_machine_as_test(Connected, settings=how)


@pytest.fixture
def machine_conn(observer: Conn) -> Conn:
    observer.execute("SET synchronous_commit TO off")
    observer.execute("CREATE TABLE final_states (hold_id bigint PRIMARY KEY, state text NOT NULL)")
    return observer


def test_no_sequence_of_operations_breaks_an_invariant(dsn: str, machine_conn: Conn) -> None:
    run_machine(dsn, machine_conn, SEQUENCES)


@pytest.mark.demonstration
@pytest.mark.parametrize(("sound", "broken"), PLANTED)
def test_a_bug_planted_in_the_sweeper_is_found(
    dsn: str, machine_conn: Conn, monkeypatch: pytest.MonkeyPatch, sound: str, broken: str
) -> None:
    assert sound in sweeper.SWEEP
    monkeypatch.setattr(sweeper, "SWEEP", sweeper.SWEEP.replace(sound, broken))

    with pytest.raises((AssertionError, psycopg.IntegrityError)):
        run_machine(dsn, machine_conn, UNTIL_FOUND)
