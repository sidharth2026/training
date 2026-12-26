"""A4.2: buying a ticket charges once, and frees a ticket only when nobody paid for it."""

import json
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import LiteralString, NamedTuple

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import TupleRow
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    BLOCKED,
    CLIENTS,
    CONNECTIONS,
    Clock,
    Provider,
    Shop,
    assert_invalid_order,
    assert_refused,
    broken_connection,
    order,
    rows,
    serving,
    silence,
    status,
)
from tests.day03.test_checkout import post as order_book
from training.day02.transactions import Conn
from training.day04.holds import confirm, release, reserve, start_payment

PRICE = 49_900
HIGHEST_PRICE = 92_233_720_368_547_758
LEASE = timedelta(minutes=5)
REQUEST_ID = "tickets:client-a:key-1"
CHARGE = {"amount_minor": PRICE, "currency": "INR"}
ONE_ATTEMPT = [("POST", REQUEST_ID), ("GET", REQUEST_ID)]
ANSWER_CODES = {"confirmed": 201, "released": 402, "held": 202, "in_doubt": 202}
REFUSED_BY_PAYSTUB = "PayStub refused every attempt and has no charge for this key"

PURCHASES: LiteralString = """
    SELECT h.hold_id, h.request_id, h.event_id, h.quantity, h.state,
           h.payment_started_at IS NOT NULL, h.evidence, p.amount_minor, p.charge_id
    FROM holds h LEFT JOIN payments p USING (hold_id) ORDER BY h.hold_id
"""
EVERYTHING: LiteralString = """
    SELECT 'event', e::text FROM events e
    UNION ALL
    SELECT 'hold', h::text FROM holds h
    UNION ALL
    SELECT 'payment', p::text FROM payments p
    UNION ALL
    SELECT 'reconciliation', r::text FROM reconciliations r
    ORDER BY 1, 2
"""
OPEN_RECONCILIATIONS: LiteralString = """
    SELECT request_id FROM reconciliations WHERE resolved_at IS NULL
"""
END_LEASE: LiteralString = """
    UPDATE holds SET expires_at = clock_timestamp() - interval '1 second' WHERE request_id = %s
"""
SWEEP: LiteralString = """
    WITH swept AS (
        UPDATE holds SET state = 'in_doubt', expires_at = clock_timestamp()
        WHERE request_id = %s AND state = 'held' RETURNING hold_id, request_id
    )
    INSERT INTO reconciliations (hold_id, request_id, reason)
    SELECT hold_id, request_id, 'the lease ended' FROM swept
"""
SETTLE_AS_NOT_CHARGED: LiteralString = """
    WITH settled AS (
        UPDATE holds
        SET state = 'released', evidence = 'no charge', resolved_at = clock_timestamp()
        WHERE request_id = %s AND state = 'in_doubt' RETURNING hold_id
    )
    UPDATE reconciliations r
    SET resolution = 'released', evidence = 'no charge', resolved_at = clock_timestamp()
    FROM settled WHERE r.hold_id = settled.hold_id
"""
RELEASE_WHEN_THE_AMOUNT_IS_STORED: LiteralString = """
    CREATE FUNCTION sweep() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE holds SET state = 'released', resolved_at = clock_timestamp()
        WHERE hold_id = NEW.hold_id;
        RETURN NULL;
    END $$;
    CREATE TRIGGER swept AFTER INSERT ON payments FOR EACH ROW EXECUTE FUNCTION sweep()
"""
FAIL: LiteralString = """
    CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql
    AS $$ BEGIN RAISE EXCEPTION 'broken on purpose'; END $$
"""
FAIL_AT_THE_AMOUNT: LiteralString = """
    CREATE TRIGGER broken BEFORE INSERT ON payments FOR EACH ROW EXECUTE FUNCTION fail()
"""
FAIL_AT_THE_START: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds
    FOR EACH ROW WHEN (NEW.payment_started_at IS NOT NULL) EXECUTE FUNCTION fail()
"""
FAIL_AT_THE_CHARGE_ID: LiteralString = """
    CREATE TRIGGER broken BEFORE INSERT OR UPDATE ON payments
    FOR EACH ROW WHEN (NEW.charge_id IS NOT NULL) EXECUTE FUNCTION fail()
"""
FAIL_AT_CONFIRM: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds
    FOR EACH ROW WHEN (NEW.state = 'confirmed') EXECUTE FUNCTION fail()
"""
FAIL_AT_THE_COMMIT_OF_CONFIRM: LiteralString = """
    CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON holds DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (NEW.state = 'confirmed') EXECUTE FUNCTION fail()
"""
FAIL_AT_RELEASE: LiteralString = """
    CREATE TRIGGER broken BEFORE UPDATE ON holds
    FOR EACH ROW WHEN (NEW.state = 'released') EXECUTE FUNCTION fail()
"""


class Purchase(NamedTuple):
    hold_id: int
    request_id: str
    event_id: int
    quantity: int
    state: str
    started: bool
    evidence: str | None
    amount: int | None
    charge_id: str | None


class BoxOffice:
    def __init__(self, dsn: str, url: str, clients: ExitStack[bool | None]) -> None:
        self.dsn = dsn
        self.url = url
        self.clients = clients
        self.naps: list[float] = []

    def nap(self, seconds: float) -> None:
        self.naps.append(seconds)
        if len(self.naps) > 100:
            raise RuntimeError("the attempts do not stop")

    def open(
        self,
        *,
        price: int = PRICE,
        lease: timedelta = LEASE,
        read_timeout: float = 8,
        url: str | None = None,
        dsn: str | None = None,
        raise_server_exceptions: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> TestClient:
        from training.day04.api import create_app

        client = httpx.Client(
            base_url=url or self.url,
            timeout=httpx.Timeout(8, read=read_timeout),
            trust_env=False,
            verify=False,
        )
        self.clients.enter_context(client)
        app = create_app(
            dsn or self.dsn, CLIENTS, price, client, lease=lease, clock=clock, sleep=self.nap
        )
        return TestClient(app, raise_server_exceptions=raise_server_exceptions)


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
def db(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn, autocommit=True, application_name="observer") as conn:
        yield conn


@pytest.fixture
def clients() -> Iterator[ExitStack[bool | None]]:
    with ExitStack() as clients:
        yield clients


@pytest.fixture
def office(dsn: str, provider: Provider, clients: ExitStack[bool | None]) -> BoxOffice:
    return BoxOffice(dsn, provider.url, clients)


@pytest.fixture
def concert(db: Conn) -> int:
    return add_event(db, 10)


def add_event(db: Conn, capacity: int) -> int:
    added = db.execute(
        "INSERT INTO events (name, capacity) VALUES ('concert', %s) RETURNING event_id", (capacity,)
    ).fetchone()
    assert added is not None
    event_id: int = added[0]
    return event_id


def tickets(quantity: object = 1, **others: object) -> bytes:
    return json.dumps({"quantity": quantity, **others}).encode()


def buy(
    client: TestClient,
    event_id: object,
    content: bytes = b'{"quantity": 1}',
    key: bytes | None = b"key-1",
    token: str | None = "token-a",
) -> httpx.Response:
    headers = [(b"Content-Type", b"application/json")]
    if key is not None:
        headers.append((b"Idempotency-Key", key))
    if token is not None:
        headers.append((b"Authorization", f"Bearer {token}".encode()))
    reply: httpx.Response = client.post(
        f"/events/{event_id}/purchases", content=content, headers=headers
    )
    return reply


def purchases(db: Conn) -> list[Purchase]:
    return [Purchase(*row) for row in rows(db, PURCHASES)]


def leave_behind(
    db: Conn,
    event_id: int,
    *,
    amount: int | None = None,
    started: bool = False,
    charge_id: str | None = None,
) -> int:
    hold = reserve(db, event_id, REQUEST_ID, 1, LEASE)
    if amount is not None:
        db.execute(
            "INSERT INTO payments (hold_id, amount_minor) VALUES (%s, %s)", (hold.hold_id, amount)
        )
    if started:
        start_payment(db, REQUEST_ID)
    if charge_id is not None:
        db.execute(
            "UPDATE payments SET charge_id = %s WHERE hold_id = %s", (charge_id, hold.hold_id)
        )
    return hold.hold_id


def on_the_first_call(action: Callable[[], object]) -> Callable[[str], None]:
    pending = [action]

    def during(method: str) -> None:
        if pending:
            pending.pop()()

    return during


@contextmanager
def payment_under_way(
    provider: Provider, client: TestClient, event_id: int
) -> Iterator[Callable[[], httpx.Response]]:
    arrived, go_on = threading.Event(), threading.Event()

    def hold(method: str) -> None:
        arrived.set()
        go_on.wait(timeout=3)

    provider.during = hold
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        first = pool.submit(buy, client, event_id)
        assert arrived.wait(timeout=5), "PayStub was not called"

        def finish() -> httpx.Response:
            go_on.set()
            return first.result(timeout=20)

        yield finish
    finally:
        go_on.set()
        pool.shutdown(wait=False, cancel_futures=True)


def rush(dsn: str, db: Conn, buyers: list[Callable[[], httpx.Response]]) -> list[httpx.Response]:
    pool = ThreadPoolExecutor(max_workers=len(buyers))
    try:
        with psycopg.connect(dsn) as gate:
            gate.execute("LOCK TABLE holds IN ACCESS EXCLUSIVE MODE")
            replies = [pool.submit(buyer) for buyer in buyers]
            give_up = time.monotonic() + 5
            while time.monotonic() < give_up and not any(reply.done() for reply in replies):
                if db.execute(BLOCKED).fetchone() == (len(buyers),):
                    break
                time.sleep(0.005)
        return [reply.result(timeout=30) for reply in replies]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def is_logged(caplog: pytest.LogCaptureFixture, level: int, *parts: str) -> bool:
    return any(
        record.levelno == level and all(part in record.getMessage() for part in parts)
        for record in caplog.records
    )


def assert_answered(reply: httpx.Response, purchase: Purchase, state: str) -> None:
    assert purchase.state == state
    assert reply.status_code == ANSWER_CODES[state]
    assert reply.json() == {
        "hold_id": purchase.hold_id,
        "request_id": purchase.request_id,
        "quantity": purchase.quantity,
        "state": state,
    }


def assert_bought(db: Conn, provider: Provider, reply: httpx.Response) -> None:
    [purchase] = purchases(db)
    assert_answered(reply, purchase, "confirmed")
    assert purchase.request_id == REQUEST_ID
    assert purchase.started
    assert (purchase.amount, purchase.charge_id) == (PRICE, "ch_1")
    assert provider.charges == {REQUEST_ID: {"charge_id": "ch_1", **CHARGE}}


def assert_left_held(db: Conn, reply: httpx.Response) -> None:
    [purchase] = purchases(db)
    assert_answered(reply, purchase, "held")
    assert purchase.started
    assert (purchase.amount, purchase.charge_id, purchase.evidence) == (PRICE, None, None)


def test_ok_is_confirmed_with_one_charge(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    provider.set_fault("ok")

    reply = buy(office.open(), concert)

    assert_bought(db, provider, reply)
    assert provider.calls == [("POST", REQUEST_ID)]
    assert provider.bodies == [CHARGE]


def test_fail_before_is_released_with_no_charge(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    provider.set_fault("fail_before")

    reply = buy(office.open(), concert)

    [purchase] = purchases(db)
    assert_answered(reply, purchase, "released")
    assert purchase.evidence == REFUSED_BY_PAYSTUB
    assert (purchase.amount, purchase.charge_id) == (PRICE, None)
    assert provider.charges == {}
    assert provider.calls == ONE_ATTEMPT * 3


def test_fail_after_is_confirmed_with_one_charge(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    provider.set_fault("fail_after")

    reply = buy(office.open(), concert)

    assert_bought(db, provider, reply)


def test_slow_is_confirmed_with_one_charge(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    provider.set_fault("slow")

    reply = buy(office.open(read_timeout=0.25), concert)

    assert_bought(db, provider, reply)


def test_paystub_stopped_stays_held_with_its_payment_started(
    db: Conn, office: BoxOffice, concert: int, caplog: pytest.LogCaptureFixture
) -> None:
    with serving(status(500)) as url:
        assert httpx.get(url, timeout=5, trust_env=False).status_code == 500

    reply = buy(office.open(url=url), concert)

    assert_left_held(db, reply)
    assert len(office.naps) == 2
    assert is_logged(caplog, logging.WARNING, REQUEST_ID, "charge: ConnectError")


@pytest.mark.parametrize(
    ("posts", "lookups"),
    [
        pytest.param([silence] * 3, [], id="timeout"),
        pytest.param([broken_connection] * 3, [], id="broken connection"),
        pytest.param([status(502)] * 3, [], id="502"),
        pytest.param([status(504)] * 3, [], id="504"),
        pytest.param([status(503), silence, status(503)], [], id="timeout between refusals"),
        pytest.param([status(500)], [silence], id="lookup timeout"),
        pytest.param([status(500)], [status(500)], id="lookup 500"),
    ],
)
def test_a_timeout_with_no_charge_on_record_is_not_released(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    posts: list[ASGIApp],
    lookups: list[ASGIApp],
) -> None:
    provider.posts = list(posts)
    provider.lookups = list(lookups)

    reply = buy(office.open(read_timeout=0.25), concert)

    assert provider.charges == {}
    assert_left_held(db, reply)


@pytest.mark.parametrize(
    ("code", "attempts"),
    [pytest.param(500, 1, id="500"), pytest.param(503, 3, id="503")],
)
def test_a_server_error_is_released_only_after_asking_about_the_key(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, code: int, attempts: int
) -> None:
    seen: list[tuple[str, str]] = []
    provider.posts = [status(code)] * attempts
    provider.during = lambda method: seen.append((method, purchases(db)[0].state))

    reply = buy(office.open(), concert)

    assert seen == [("POST", "held"), ("GET", "held")] * attempts
    assert provider.calls == ONE_ATTEMPT * attempts
    [purchase] = purchases(db)
    assert_answered(reply, purchase, "released")
    assert purchase.evidence == REFUSED_BY_PAYSTUB


def test_attempts_stop_when_the_time_is_up(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    clock = Clock()

    def work(method: str) -> None:
        clock.now += 3

    provider.set_fault("fail_before")
    provider.during = work

    reply = buy(office.open(clock=clock), concert)

    assert provider.calls == ONE_ATTEMPT
    assert_answered(reply, purchases(db)[0], "released")


def test_the_payment_is_on_record_before_paystub_is_called(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    seen: list[tuple[str, list[Purchase]]] = []
    provider.during = lambda method: seen.append((method, purchases(db)))

    reply = buy(office.open(), concert, tickets(2))

    [(method, [purchase])] = seen
    assert method == "POST"
    assert purchase[1:] == (REQUEST_ID, concert, 2, "held", True, None, 2 * PRICE, None)
    assert reply.status_code == 201


@pytest.mark.parametrize(
    "died_before",
    [pytest.param(False, id="first attempt"), pytest.param(True, id="repeat that goes on")],
)
def test_no_database_connection_is_in_use_during_a_call_to_paystub(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, died_before: bool
) -> None:
    seen: list[tuple[str, list[TupleRow]]] = []

    def look(method: str) -> None:
        give_up = time.monotonic() + 1
        while (connections := rows(db, CONNECTIONS)) and time.monotonic() < give_up:
            time.sleep(0.01)
        seen.append((method, connections))

    if died_before:
        leave_behind(db, concert)
    provider.posts = [status(503), status(504)]
    provider.during = look

    reply = buy(office.open(), concert)

    assert seen == [("POST", []), ("GET", []), ("POST", []), ("GET", []), ("POST", [])]
    assert_bought(db, provider, reply)


@pytest.mark.parametrize(
    ("token", "key", "request_id"),
    [
        pytest.param("token-a", b"cart-881-1", "tickets:client-a:cart-881-1", id="ordinary"),
        pytest.param(
            "token-a", b"Az09_.-~:/?#%+", "tickets:client-a:Az09_.-~%3A%2F%3F%23%25%2B", id="key"
        ),
        pytest.param("token-c", b"cart:1", "tickets:north%3A7%2F%C3%A9:cart%3A1", id="client id"),
        pytest.param(
            "token-a", b"%" * 200, "tickets:client-a:" + "%25" * 200, id="longest key, all encoded"
        ),
    ],
)
def test_paystub_receives_the_request_id_of_the_hold(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    token: str,
    key: bytes,
    request_id: str,
) -> None:
    provider.set_fault("fail_after")

    reply = buy(office.open(), concert, key=key, token=token)

    assert provider.calls == [("POST", request_id), ("GET", request_id)]
    assert provider.charges.keys() == {request_id}
    [purchase] = purchases(db)
    assert purchase.request_id == request_id
    assert_answered(reply, purchase, "confirmed")


def test_the_same_key_in_the_bookshop_is_another_purchase(
    dsn: str,
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    clients: ExitStack[bool | None],
    concert: int,
) -> None:
    from training.day03.schema import create_tables

    create_tables(db)
    bookshop = Shop(dsn, provider.url, clients).open(prices={"sicp-2e": PRICE})
    assert order_book(bookshop, order("sicp-2e")).json()["status"] == "paid"

    reply = buy(office.open(), concert)

    [purchase] = purchases(db)
    assert_answered(reply, purchase, "confirmed")
    assert purchase.charge_id == "ch_2"
    assert provider.charges == {
        "client-a:key-1": {"charge_id": "ch_1", **CHARGE},
        REQUEST_ID: {"charge_id": "ch_2", **CHARGE},
    }


def test_two_clients_with_the_same_key_both_buy(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    client = office.open()

    reply_a = buy(client, concert, token="token-a")
    reply_b = buy(client, concert, token="token-b")

    [bought_a, bought_b] = purchases(db)
    assert_answered(reply_a, bought_a, "confirmed")
    assert_answered(reply_b, bought_b, "confirmed")
    assert [bought_a.request_id, bought_b.request_id] == [REQUEST_ID, "tickets:client-b:key-1"]
    assert provider.charges == {
        "tickets:client-a:key-1": {"charge_id": "ch_1", **CHARGE},
        "tickets:client-b:key-1": {"charge_id": "ch_2", **CHARGE},
    }


@pytest.mark.parametrize(
    ("posts", "state"),
    [
        pytest.param([], "confirmed", id="paid"),
        pytest.param([status(400)], "released", id="not paid"),
        pytest.param([status(504)] * 3, "held", id="unknown"),
    ],
)
def test_a_repeat_gets_the_same_answer_and_charges_nothing(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    posts: list[ASGIApp],
    state: str,
) -> None:
    provider.posts = list(posts)
    client, restarted = office.open(), office.open(price=1)
    first = buy(client, concert)
    assert_answered(first, purchases(db)[0], state)
    calls = list(provider.calls)

    for ends_the_lease in (False, True):
        if ends_the_lease:
            db.execute(END_LEASE, (REQUEST_ID,))
        before = rows(db, EVERYTHING)
        for repeat in [buy(client, concert), buy(restarted, concert)]:
            assert repeat.status_code == first.status_code
            assert repeat.content == first.content
        assert rows(db, EVERYTHING) == before

    assert provider.calls == calls


def test_a_repeat_during_the_payment_is_202_and_charges_nothing(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    client, restarted = office.open(), office.open(price=1)

    with payment_under_way(provider, client, concert) as finish:
        before = rows(db, EVERYTHING)
        for repeat in [buy(client, concert), buy(restarted, concert)]:
            assert_left_held(db, repeat)
        assert rows(db, EVERYTHING) == before
        assert provider.calls == [("POST", REQUEST_ID)]
        reply = finish()

    assert_bought(db, provider, reply)
    assert buy(restarted, concert).content == reply.content
    assert provider.bodies == [CHARGE]


@pytest.mark.parametrize(
    "died_before",
    [pytest.param(False, id="new"), pytest.param(True, id="of a purchase that died")],
)
def test_ten_identical_requests_at_once_charge_once(
    dsn: str, db: Conn, provider: Provider, office: BoxOffice, concert: int, died_before: bool
) -> None:
    if died_before:
        leave_behind(db, concert)
    offices = [office.open(), office.open()]

    def request(n: int) -> Callable[[], httpx.Response]:
        return lambda: buy(TestClient(offices[n % 2].app), concert)

    replies = rush(dsn, db, [request(n) for n in range(10)])

    assert {reply.status_code for reply in replies} <= {201, 202}
    bought = [reply for reply in replies if reply.status_code == 201]
    assert bought
    assert len({reply.content for reply in bought}) == 1
    assert {reply.json()["state"] for reply in replies if reply not in bought} <= {"held"}
    assert provider.bodies == [CHARGE]
    assert_bought(db, provider, bought[0])


def test_a_repeat_after_the_lease_ended_does_not_release_a_payment_under_way(
    db: Conn, provider: Provider, office: BoxOffice
) -> None:
    last_ticket = add_event(db, 1)
    client = office.open()

    with payment_under_way(provider, client, last_ticket) as finish:
        db.execute(END_LEASE, (REQUEST_ID,))
        before = rows(db, EVERYTHING)
        for repeat in [buy(client, last_ticket), buy(client, last_ticket)]:
            assert_left_held(db, repeat)
        rival = buy(client, last_ticket, key=b"key-2", token="token-b")
        assert_refused(rival, 409, "NOT_ENOUGH_TICKETS")
        assert rows(db, EVERYTHING) == before
        assert provider.calls == [("POST", REQUEST_ID)]
        reply = finish()

    assert_bought(db, provider, reply)


@pytest.mark.parametrize(
    "found",
    [
        pytest.param(None, id="held"),
        pytest.param(END_LEASE, id="held past its lease"),
        pytest.param(SWEEP, id="in doubt"),
    ],
)
def test_a_repeat_confirms_a_purchase_whose_charge_is_on_record(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, found: LiteralString | None
) -> None:
    hold_id = leave_behind(db, concert, amount=PRICE, started=True, charge_id="ch_7")
    if found is not None:
        db.execute(found, (REQUEST_ID,))
    client = office.open(price=1)

    reply = buy(client, concert)

    [purchase] = purchases(db)
    assert purchase.hold_id == hold_id
    assert_answered(reply, purchase, "confirmed")
    assert (purchase.amount, purchase.charge_id) == (PRICE, "ch_7")
    assert rows(db, OPEN_RECONCILIATIONS) == []
    assert buy(client, concert).content == reply.content
    assert provider.calls == []


@pytest.mark.parametrize("settled", ["confirmed", "released"])
def test_a_repeat_after_a_doubt_is_settled_gets_the_final_answer(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, settled: str
) -> None:
    provider.posts = [status(504)] * 3
    client = office.open()
    assert_left_held(db, buy(client, concert))
    calls = list(provider.calls)

    db.execute(SWEEP, (REQUEST_ID,))
    in_doubt = buy(client, concert)
    assert_answered(in_doubt, purchases(db)[0], "in_doubt")
    assert rows(db, OPEN_RECONCILIATIONS) == [(REQUEST_ID,)]

    if settled == "confirmed":
        db.execute("UPDATE payments SET charge_id = 'ch_7'")
        confirm(db, REQUEST_ID)
    else:
        db.execute(SETTLE_AS_NOT_CHARGED, (REQUEST_ID,))
    before = rows(db, EVERYTHING)
    final = buy(client, concert)

    assert_answered(final, purchases(db)[0], settled)
    assert buy(client, concert).content == final.content
    assert rows(db, EVERYTHING) == before
    assert provider.calls == calls


@pytest.mark.parametrize(
    "amount",
    [
        pytest.param(None, id="before the amount was stored"),
        pytest.param(PRICE, id="before the payment was started"),
    ],
)
def test_a_repeat_finishes_a_purchase_that_died_before_paying(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, amount: int | None
) -> None:
    hold_id = leave_behind(db, concert, amount=amount)

    reply = buy(office.open(), concert)

    assert_bought(db, provider, reply)
    assert reply.json()["hold_id"] == hold_id
    assert provider.bodies == [CHARGE]


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(FAIL_AT_THE_AMOUNT, id="at the amount"),
        pytest.param(FAIL_AT_THE_START, id="at the start of the payment"),
    ],
)
def test_a_failure_before_paying_charges_nothing_and_a_repeat_goes_on(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, broken: LiteralString
) -> None:
    db.execute(FAIL)
    db.execute(broken)
    client = office.open(raise_server_exceptions=False)

    reply = buy(client, concert)

    assert reply.status_code == 500
    [purchase] = purchases(db)
    assert (purchase.state, purchase.started) == ("held", False)
    assert provider.calls == []
    db.execute("DROP FUNCTION fail() CASCADE")
    assert_bought(db, provider, buy(client, concert))


@pytest.mark.parametrize(
    "delay",
    [
        "died before the amount was stored",
        "died before the payment was started",
        "first attempt held up",
        "first attempt held up and swept",
    ],
)
def test_a_purchase_whose_lease_ended_before_paying_is_released_and_not_charged(
    db: Conn, provider: Provider, office: BoxOffice, delay: str
) -> None:
    last_ticket = add_event(db, 1)
    lease = LEASE
    if delay == "first attempt held up":
        lease = timedelta(microseconds=1)
    elif delay == "first attempt held up and swept":
        db.execute(RELEASE_WHEN_THE_AMOUNT_IS_STORED)
    else:
        stored = delay == "died before the payment was started"
        leave_behind(db, last_ticket, amount=PRICE if stored else None)
        db.execute(END_LEASE, (REQUEST_ID,))

    reply = buy(office.open(lease=lease), last_ticket)

    [purchase] = purchases(db)
    assert_answered(reply, purchase, "released")
    assert not purchase.started
    assert (purchase.evidence, purchase.charge_id) == (None, None)
    assert buy(office.open(), last_ticket).content == reply.content
    assert provider.calls == []
    db.execute("DROP FUNCTION IF EXISTS sweep() CASCADE")
    assert buy(office.open(), last_ticket, key=b"key-2").status_code == 201


@pytest.mark.parametrize("other", ["quantity", "event", "sold out event", "unknown event"])
def test_a_key_reused_for_another_quantity_or_event_is_refused(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, other: str
) -> None:
    events = {
        "quantity": concert,
        "event": add_event(db, 10),
        "sold out event": add_event(db, 0),
        "unknown event": 999_999,
    }
    client = office.open()
    first = buy(client, concert)
    before = rows(db, EVERYTHING)

    reply = buy(client, events[other], tickets(2 if other == "quantity" else 1))

    assert_refused(reply, 422, "IDEMPOTENCY_KEY_REUSED")
    assert rows(db, EVERYTHING) == before
    assert provider.calls == [("POST", REQUEST_ID)]
    assert buy(client, concert).content == first.content


@pytest.mark.parametrize("fault", ["ok", "fail_after"])
def test_twenty_buyers_for_five_tickets_confirm_five_and_charge_five(
    dsn: str, db: Conn, provider: Provider, office: BoxOffice, fault: str
) -> None:
    provider.set_fault(fault)
    event_id = add_event(db, 5)
    client = office.open()

    def buyer(n: int) -> Callable[[], httpx.Response]:
        return lambda: buy(TestClient(client.app), event_id, key=f"key-{n}".encode())

    replies = rush(dsn, db, [buyer(n) for n in range(20)])

    winners = [reply for reply in replies if reply.status_code == 201]
    assert len(winners) == 5
    for reply in replies:
        if reply not in winners:
            assert_refused(reply, 409, "NOT_ENOUGH_TICKETS")
    bought = {purchase.request_id: purchase for purchase in purchases(db)}
    assert len(bought) == 5
    for reply in winners:
        assert_answered(reply, bought[reply.json()["request_id"]], "confirmed")
    assert {request_id: charge["charge_id"] for request_id, charge in provider.charges.items()} == {
        request_id: purchase.charge_id for request_id, purchase in bought.items()
    }


def test_twenty_buyers_refused_by_paystub_leave_every_ticket_free(
    dsn: str, db: Conn, provider: Provider, office: BoxOffice
) -> None:
    provider.set_fault("fail_before")
    event_id = add_event(db, 5)
    client = office.open()

    def buyer(n: int) -> Callable[[], httpx.Response]:
        return lambda: buy(TestClient(client.app), event_id, key=f"key-{n}".encode())

    replies = rush(dsn, db, [buyer(n) for n in range(20)])

    assert {reply.status_code for reply in replies} <= {402, 409}
    released = [reply.json()["request_id"] for reply in replies if reply.status_code == 402]
    assert len(released) >= 5
    assert {purchase.request_id for purchase in purchases(db)} == set(released)
    assert {(p.state, p.evidence) for p in purchases(db)} == {("released", REFUSED_BY_PAYSTUB)}
    assert provider.charges == {}
    provider.set_fault("ok")
    assert buy(client, event_id, tickets(5), key=b"key-all").status_code == 201


def test_a_released_ticket_can_be_bought_by_someone_else(
    db: Conn, provider: Provider, office: BoxOffice
) -> None:
    last_ticket = add_event(db, 1)
    client = office.open()
    provider.set_fault("fail_before")
    refused = buy(client, last_ticket, token="token-a")
    assert refused.status_code == 402
    provider.set_fault("ok")

    reply = buy(client, last_ticket, token="token-b")

    [released, bought] = purchases(db)
    assert_answered(reply, bought, "confirmed")
    assert_answered(buy(client, last_ticket, token="token-a"), released, "released")
    assert provider.charges.keys() == {"tickets:client-b:key-1"}


def test_not_enough_tickets_is_409_and_the_key_stays_free(
    db: Conn, provider: Provider, office: BoxOffice
) -> None:
    two_tickets = add_event(db, 2)
    reserve(db, two_tickets, "someone else", 1, LEASE)
    client = office.open()
    before = rows(db, EVERYTHING)

    for reply in [buy(client, two_tickets, tickets(2)), buy(client, two_tickets, tickets(2))]:
        assert_refused(reply, 409, "NOT_ENOUGH_TICKETS")

    assert rows(db, EVERYTHING) == before
    assert provider.calls == []
    release(db, "someone else")
    reply = buy(client, two_tickets, tickets(2))
    assert_answered(reply, purchases(db)[-1], "confirmed")
    assert provider.calls == [("POST", REQUEST_ID)]


@pytest.mark.parametrize("event_id", [0, -1, 999_999, 2**63, 10**30])
def test_an_unknown_event_is_404(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, event_id: int
) -> None:
    client = office.open()
    before = rows(db, EVERYTHING)

    reply = buy(client, event_id)

    assert_refused(reply, 404, "EVENT_NOT_FOUND")
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []
    assert_bought(db, provider, buy(client, concert))


@pytest.mark.parametrize(
    ("price", "quantity", "amount"),
    [
        pytest.param(1, 1, 1, id="the lowest price"),
        pytest.param(PRICE, 3, 149_700, id="three"),
        pytest.param(HIGHEST_PRICE, 100, 9_223_372_036_854_775_800, id="the highest amount"),
    ],
)
def test_the_amount_is_the_price_times_the_quantity(
    db: Conn, provider: Provider, office: BoxOffice, price: int, quantity: int, amount: int
) -> None:
    event_id = add_event(db, 100)

    reply = buy(office.open(price=price), event_id, tickets(quantity))

    assert provider.bodies == [{"amount_minor": amount, "currency": "INR"}]
    [purchase] = purchases(db)
    assert (purchase.quantity, purchase.amount) == (quantity, amount)
    assert_answered(reply, purchase, "confirmed")


def test_a_new_price_does_not_change_a_purchase_under_way(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    leave_behind(db, concert, amount=PRICE)

    reply = buy(office.open(price=2 * PRICE), concert)

    assert provider.bodies == [CHARGE]
    assert_bought(db, provider, reply)


@pytest.mark.parametrize(
    "ending",
    [pytest.param(END_LEASE, id="not swept yet"), pytest.param(SWEEP, id="swept")],
)
def test_a_payment_that_outlasts_its_lease_is_still_confirmed(
    db: Conn, provider: Provider, office: BoxOffice, concert: int, ending: LiteralString
) -> None:
    provider.during = on_the_first_call(lambda: db.execute(ending, (REQUEST_ID,)))

    reply = buy(office.open(), concert)

    assert_bought(db, provider, reply)
    assert rows(db, OPEN_RECONCILIATIONS) == []


def test_not_paid_on_a_hold_in_doubt_is_left_to_the_reconciler(
    db: Conn, provider: Provider, office: BoxOffice, concert: int
) -> None:
    provider.set_fault("fail_before")
    provider.during = on_the_first_call(lambda: db.execute(SWEEP, (REQUEST_ID,)))

    reply = buy(office.open(), concert)

    [purchase] = purchases(db)
    assert_answered(reply, purchase, "in_doubt")
    assert (purchase.evidence, purchase.charge_id) == (None, None)
    assert rows(db, OPEN_RECONCILIATIONS) == [(REQUEST_ID,)]
    assert provider.charges == {}


@pytest.mark.parametrize(
    "swept",
    [pytest.param(False, id="while held"), pytest.param(True, id="by the reconciler")],
)
def test_a_charge_for_a_released_hold_is_kept_on_record_and_logged(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    swept: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def give_the_ticket_away() -> None:
        if swept:
            db.execute(SWEEP, (REQUEST_ID,))
            db.execute(SETTLE_AS_NOT_CHARGED, (REQUEST_ID,))
        else:
            release(db, REQUEST_ID, evidence="no charge")

    provider.during = on_the_first_call(give_the_ticket_away)
    client = office.open()

    reply = buy(client, concert)

    [purchase] = purchases(db)
    assert_answered(reply, purchase, "released")
    assert (purchase.evidence, purchase.charge_id) == ("no charge", "ch_1")
    assert provider.charges == {REQUEST_ID: {"charge_id": "ch_1", **CHARGE}}
    assert is_logged(caplog, logging.ERROR, REQUEST_ID, "ch_1")
    before = rows(db, EVERYTHING)
    assert buy(client, concert).content == reply.content
    assert rows(db, EVERYTHING) == before
    assert provider.calls == [("POST", REQUEST_ID)]


@pytest.mark.parametrize(
    ("released", "repeated"),
    [
        pytest.param(False, "held", id="held"),
        pytest.param(True, "released", id="released meanwhile"),
    ],
)
def test_a_charge_id_that_cannot_be_stored_is_logged(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    released: bool,
    repeated: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if released:
        provider.during = on_the_first_call(lambda: release(db, REQUEST_ID, evidence="no charge"))
    db.execute(FAIL)
    db.execute(FAIL_AT_THE_CHARGE_ID)
    client = office.open(raise_server_exceptions=False)

    reply = buy(client, concert)

    assert reply.status_code == 500
    assert is_logged(caplog, logging.ERROR, REQUEST_ID, "ch_1")
    [purchase] = purchases(db)
    assert (purchase.state, purchase.charge_id) == (repeated, None)
    assert_answered(buy(client, concert), purchase, repeated)
    assert provider.calls == [("POST", REQUEST_ID)]


def test_a_charge_id_is_logged_when_the_database_cannot_be_reached(
    dsn: str,
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    service_file = tmp_path / "services.conf"
    monkeypatch.setenv("PGSERVICEFILE", str(service_file))

    def point_the_service_at(settings: Mapping[str, object]) -> None:
        lines = [f"{name}={value}" for name, value in settings.items()]
        service_file.write_text("\n".join(["[tickets]", *lines, ""]))

    settings = conninfo_to_dict(dsn)
    point_the_service_at(settings)
    unreachable = {**settings, "host": "127.0.0.1", "port": 1}
    provider.during = on_the_first_call(lambda: point_the_service_at(unreachable))
    client = office.open(dsn="service=tickets", raise_server_exceptions=False)

    reply = buy(client, concert)

    assert reply.status_code == 500
    assert is_logged(caplog, logging.ERROR, REQUEST_ID, "ch_1")
    point_the_service_at(settings)
    assert_left_held(db, buy(client, concert))
    assert provider.calls == [("POST", REQUEST_ID)]


@pytest.mark.parametrize(
    ("broken", "posts", "charge_id", "repeated"),
    [
        pytest.param(FAIL_AT_THE_CHARGE_ID, [], None, "held", id="at the charge id"),
        pytest.param(FAIL_AT_CONFIRM, [], "ch_1", "confirmed", id="at confirm"),
        pytest.param(
            FAIL_AT_THE_COMMIT_OF_CONFIRM, [], "ch_1", "confirmed", id="at the commit of confirm"
        ),
        pytest.param(FAIL_AT_RELEASE, [status(400)], None, "held", id="at release"),
    ],
)
def test_a_failure_to_record_the_outcome_leaves_the_hold_held(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    broken: LiteralString,
    posts: list[ASGIApp],
    charge_id: str | None,
    repeated: str,
) -> None:
    provider.posts = list(posts)
    db.execute(FAIL)
    db.execute(broken)
    client = office.open(raise_server_exceptions=False)

    reply = buy(client, concert)

    assert reply.status_code == 500
    [purchase] = purchases(db)
    assert (purchase.state, purchase.started, purchase.evidence) == ("held", True, None)
    assert (purchase.amount, purchase.charge_id) == (PRICE, charge_id)
    db.execute("DROP FUNCTION fail() CASCADE")
    calls = list(provider.calls)
    repeat = buy(client, concert)
    [purchase] = purchases(db)
    assert_answered(repeat, purchase, repeated)
    assert purchase.charge_id == charge_id
    assert provider.calls == calls


@pytest.mark.parametrize(
    ("content", "key", "token", "event", "status_code", "code"),
    [
        pytest.param(tickets(), None, "token-a", None, 400, "IDEMPOTENCY_KEY_MISSING", id="no key"),
        pytest.param(
            tickets(), b"a b", "token-a", None, 400, "IDEMPOTENCY_KEY_INVALID", id="bad key"
        ),
        pytest.param(tickets(), b"key-2", None, None, 401, "UNAUTHENTICATED", id="no token"),
        pytest.param(
            tickets(), b"key-2", "token-x", None, 401, "UNAUTHENTICATED", id="unknown token"
        ),
        pytest.param(tickets(0), b"key-2", "token-a", None, 422, None, id="quantity zero"),
        pytest.param(tickets(101), b"key-2", "token-a", None, 422, None, id="quantity 101"),
        pytest.param(tickets("2"), b"key-2", "token-a", None, 422, None, id="quantity as text"),
        pytest.param(tickets(True), b"key-2", "token-a", None, 422, None, id="quantity true"),
        pytest.param(
            tickets(float("nan")), b"key-2", "token-a", None, 422, None, id="quantity NaN"
        ),
        pytest.param(b"{}", b"key-2", "token-a", None, 422, None, id="no quantity"),
        pytest.param(
            tickets(amount_minor=1), b"key-2", "token-a", None, 422, None, id="own amount"
        ),
        pytest.param(
            tickets(**{"\ud800": 1}), b"key-2", "token-a", None, 422, None, id="lone surrogate"
        ),
        pytest.param(tickets(), b"key-2", "token-a", "abc", 422, None, id="event not an integer"),
    ],
)
def test_refused_requests_store_nothing_and_charge_nothing(
    db: Conn,
    provider: Provider,
    office: BoxOffice,
    concert: int,
    content: bytes,
    key: bytes | None,
    token: str | None,
    event: str | None,
    status_code: int,
    code: str | None,
) -> None:
    client = office.open()
    before = rows(db, EVERYTHING)

    reply = buy(client, event or concert, content, key=key, token=token)

    if code is None:
        assert_invalid_order(reply)
    else:
        assert_refused(reply, status_code, code)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []
    assert buy(client, concert, tickets(10), key=b"key-2").status_code == 201


@pytest.mark.parametrize(
    ("price", "lease", "timeout"),
    [
        pytest.param(0, LEASE, httpx.Timeout(5), id="price zero"),
        pytest.param(-1, LEASE, httpx.Timeout(5), id="negative price"),
        pytest.param(HIGHEST_PRICE + 1, LEASE, httpx.Timeout(5), id="price too high"),
        pytest.param(PRICE, timedelta(0), httpx.Timeout(5), id="lease zero"),
        pytest.param(PRICE, timedelta(seconds=-1), httpx.Timeout(5), id="negative lease"),
        pytest.param(PRICE, LEASE, httpx.Timeout(None), id="no timeout at all"),
        pytest.param(PRICE, LEASE, httpx.Timeout(5, connect=None), id="no connect timeout"),
        pytest.param(PRICE, LEASE, httpx.Timeout(5, read=None), id="no read timeout"),
        pytest.param(PRICE, LEASE, httpx.Timeout(5, write=None), id="no write timeout"),
        pytest.param(PRICE, LEASE, httpx.Timeout(5, pool=None), id="no pool timeout"),
    ],
)
def test_invalid_settings_are_refused(
    base_dsn: str, price: int, lease: timedelta, timeout: httpx.Timeout
) -> None:
    from training.day04.api import create_app

    with (
        httpx.Client(base_url="http://127.0.0.1:9", timeout=timeout, verify=False) as client,
        pytest.raises(ValueError),
    ):
        create_app(base_dsn, CLIENTS, price, client, lease=lease)


def test_the_buying_does_not_import_the_web_framework() -> None:
    check = (
        "import sys, training.day04.purchases;"
        " sys.exit(', '.join({'fastapi', 'starlette'} & sys.modules.keys()) or 0)"
    )

    done = subprocess.run([sys.executable, "-c", check], capture_output=True, text=True, timeout=30)

    assert (done.returncode, done.stderr) == (0, "")
