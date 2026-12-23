"""A3.4: the reconciler settles unknown and abandoned orders, once each and only on evidence."""

import asyncio
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from importlib import import_module
from typing import Any, LiteralString, NamedTuple, TypedDict, Unpack
from urllib.parse import quote, unquote

import httpx
import psycopg
import pytest
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg.rows import TupleRow
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tests.day03.test_checkout import (
    ANSWER_CODES,
    BLOCKED,
    CHARGE,
    CLIENTS,
    CONNECTIONS,
    EVERYTHING,
    VISIBLE_ASCII,
    Database,
    Provider,
    Shop,
    broken_connection,
    order,
    post,
    rows,
    serving,
    silence,
    status,
)
from training.day03.paystub import app as paystub_app

HOUR = 3600

ACCOUNT: LiteralString = """
    SELECT o.status, o.charge_id, k.response_code, k.response_body,
           r.order_id, r.settled_at IS NOT NULL, r.claim_id
    FROM orders o
    LEFT JOIN payment_reconciliations r USING (order_id)
    LEFT JOIN idempotency_keys k ON k.client_id = o.client_id AND k.key = %s
    WHERE o.order_id = %s
"""
EVERYTHING_ABOUT_ONE: LiteralString = """
    SELECT o::text, r::text, k::text
    FROM orders o
    LEFT JOIN payment_reconciliations r USING (order_id)
    LEFT JOIN idempotency_keys k ON k.client_id = o.client_id AND k.key = %s
    WHERE o.order_id = %s
"""
EVERYTHING_BUT_CLAIMS_AND_CHECKS: LiteralString = """
    SELECT 'order', o::text FROM orders o
    UNION ALL
    SELECT 'key', k::text FROM idempotency_keys k
    UNION ALL
    SELECT 'reconciliation', (order_id, reason, opened_at, evidence, settled_at)::text
    FROM payment_reconciliations
    ORDER BY 1, 2
"""
CONTRADICTIONS: LiteralString = """
    SELECT o.order_id FROM orders o LEFT JOIN payment_reconciliations r USING (order_id)
    WHERE (o.status = 'payment_unknown') <> (r.order_id IS NOT NULL AND r.settled_at IS NULL)
       OR (o.status = 'paid') <> (o.charge_id IS NOT NULL)
       OR (r.claim_id IS NULL) <> (r.claimed_until IS NULL)
"""
CHECKS: LiteralString = """
    SELECT evidence, checked_at, settled_at, now() FROM payment_reconciliations ORDER BY order_id
"""
CLAIMS: LiteralString = """
    SELECT claim_id IS NOT NULL,
           claimed_until > now() + interval '60 seconds',
           claimed_until <= now() + interval '120 seconds'
    FROM payment_reconciliations
"""
RENEWAL: LiteralString = """
    SELECT claim_id IS NOT NULL,
           claimed_until > now() + interval '200 seconds',
           claimed_until <= now() + interval '300 seconds',
           checked_at IS NOT NULL
    FROM payment_reconciliations WHERE order_id = %s
"""
FAIL: LiteralString = """
    CREATE SEQUENCE failures;
    CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM nextval('failures');
        RAISE EXCEPTION 'broken on purpose';
    END $$
"""
THE_FIRST_WAITS: LiteralString = """
    CREATE TABLE gate ();
    CREATE SEQUENCE arrivals;
    CREATE FUNCTION wait_if_first() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF nextval('arrivals') = 1 THEN
            LOCK TABLE gate IN SHARE MODE;
        END IF;
        RETURN NEW;
    END $$
"""
WAITING_PLACES: dict[str, LiteralString] = {
    "taking over": "CREATE TRIGGER waits BEFORE INSERT ON payment_reconciliations"
    " FOR EACH ROW EXECUTE FUNCTION wait_if_first()",
    "claiming": "CREATE TRIGGER waits BEFORE UPDATE ON payment_reconciliations"
    " FOR EACH ROW WHEN (NEW.claim_id IS NOT NULL) EXECUTE FUNCTION wait_if_first()",
}
ONE_RUN = """
import sys
import httpx
from training.day03.reconciler import reconcile
client = httpx.Client(base_url=sys.argv[2], timeout=8, trust_env=False, verify=False)
reconcile(sys.argv[1], client, lease_s=120)
"""


class Settings(TypedDict, total=False):
    abandoned_after_s: float
    no_charge_after_s: float
    lease_s: float
    limit: int


class Counts(NamedTuple):
    paid: int = 0
    not_paid: int = 0
    still_unknown: int = 0


@dataclass(frozen=True)
class Placed:
    order_id: int
    client_id: str
    key: str
    payment_key: str


class Held:
    def __init__(self, answer: ASGIApp) -> None:
        self.answer = answer
        self.arrived = threading.Event()
        self.released = threading.Event()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.arrived.set()
        await asyncio.to_thread(self.released.wait, 6)
        await self.answer(scope, receive, send)


def failing(code: int, charged: bool) -> ASGIApp:
    async def answer(scope: Scope, receive: Receive, send: Send) -> None:
        async def lose(message: Message) -> None:
            pass

        if charged:
            await paystub_app(scope, receive, lose)
        await status(code)(scope, receive, send)

    return answer


class Desk:
    def __init__(
        self, dsn: str, db: Database, provider: Provider, clients: ExitStack[bool | None]
    ) -> None:
        self.dsn = dsn
        self.db = db
        self.provider = provider
        self.shop = Shop(dsn, provider.url, clients)
        self.client = clients.enter_context(self.shop.open(sleep=lambda seconds: None))
        self.pool = ThreadPoolExecutor(max_workers=4)
        self.started: list[Future[Any]] = []
        self.held: list[Held] = []

    def place(self, key: str = "key-1", token: str = "token-a", *, charged: bool = True) -> Placed:
        self.provider.posts = [failing(500, charged)]
        self.provider.lookups = [status(500)]
        reply = post(self.client, order(), key.encode(), token)
        assert reply.status_code == 202
        return self.left_behind(key, token, "payment_unknown")

    def abandon(
        self, key: str = "key-1", token: str = "token-a", *, charged: bool = True, age: float = 120
    ) -> Placed:
        def die(seconds: float) -> None:
            raise RuntimeError("the shop died before it recorded the outcome")

        self.provider.posts = [failing(503, charged)]
        self.provider.lookups = [status(500)]
        shop = self.shop.open(sleep=die, raise_server_exceptions=False)
        reply = post(shop, order(), key.encode(), token)
        assert reply.status_code == 500
        placed = self.left_behind(key, token, "payment_pending")
        set_age(self.db, "orders", "placed_at", age, placed)
        return placed

    def left_behind(self, key: str, token: str, expected: str) -> Placed:
        self.provider.calls.clear()
        client_id = CLIENTS[token]
        payment_key = f"{quote(client_id, safe='')}:{quote(key, safe='')}"
        [(order_id, recorded)] = self.db.execute(
            "SELECT order_id, status FROM orders WHERE payment_key = %s", (payment_key,)
        ).fetchall()
        assert recorded == expected
        return Placed(order_id, client_id, key, payment_key)

    def run(
        self, url: str | None = None, read_timeout: float = 8, **settings: Unpack[Settings]
    ) -> Counts:
        from training.day03.reconciler import reconcile

        with httpx.Client(
            base_url=url or self.provider.url,
            timeout=httpx.Timeout(8, read=read_timeout),
            trust_env=False,
            verify=False,
        ) as paystub:
            report = reconcile(self.dsn, paystub, **settings)
        return Counts(report.paid, report.not_paid, report.still_unknown)

    def start[T](self, work: Callable[[], T]) -> Future[T]:
        future = self.pool.submit(work)
        self.started.append(future)
        return future

    def hold(self, answer: ASGIApp = paystub_app) -> Held:
        held = Held(answer)
        self.held.append(held)
        return held

    def close(self) -> None:
        for held in self.held:
            held.released.set()
        wait(self.started, timeout=10)
        self.pool.shutdown(wait=False, cancel_futures=True)

    @property
    def asked(self) -> list[str]:
        assert {method for method, _ in self.provider.calls} <= {"GET"}
        return [payment_key for _, payment_key in self.provider.calls]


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
def db(dsn: str) -> Iterator[Database]:
    with psycopg.connect(dsn, autocommit=True, application_name="observer") as conn:
        yield conn


@pytest.fixture
def desk(dsn: str, db: Database, provider: Provider) -> Iterator[Desk]:
    with ExitStack() as clients:
        desk = Desk(dsn, db, provider, clients)
        try:
            yield desk
        finally:
            desk.close()


@pytest.fixture
def stopped_url() -> str:
    with serving(paystub_app) as url:
        reply = httpx.get(f"{url}/charges/none", timeout=5, trust_env=False, verify=False)
        assert reply.status_code == 404
    return url


def set_age(
    db: Database, table: LiteralString, column: LiteralString, seconds: float, *placed: Placed
) -> None:
    db.execute(
        f"UPDATE {table} SET {column} = now() - make_interval(secs => %s) WHERE order_id = ANY(%s)",
        (seconds, [each.order_id for each in placed]),
    )


def opened_long_ago(db: Database, *placed: Placed) -> None:
    set_age(db, "payment_reconciliations", "opened_at", HOUR, *placed)


def let_claim_lapse(db: Database, *placed: Placed) -> None:
    set_age(db, "payment_reconciliations", "claimed_until", 1, *placed)


def everything_about(db: Database, placed: Placed) -> list[TupleRow]:
    return db.execute(EVERYTHING_ABOUT_ONE, (placed.key, placed.order_id)).fetchall()


def wait_until(happened: Callable[[], bool], what: str) -> None:
    give_up = time.monotonic() + 4
    while not happened():
        assert time.monotonic() < give_up, f"waited too long until {what}"
        time.sleep(0.005)


def assert_outcome(
    db: Database, placed: Placed, outcome: str, charge_id: str | None = None
) -> None:
    assert db.execute(ACCOUNT, (placed.key, placed.order_id)).fetchall() == [
        (
            outcome,
            charge_id,
            ANSWER_CODES[outcome],
            {"order_id": placed.order_id, "status": outcome},
            placed.order_id,
            outcome != "payment_unknown",
            None,
        )
    ]
    assert rows(db, CONTRADICTIONS) == []


def assert_pending(db: Database, placed: Placed) -> None:
    assert db.execute(ACCOUNT, (placed.key, placed.order_id)).fetchall() == [
        ("payment_pending", None, None, None, None, False, None)
    ]
    assert rows(db, CONTRADICTIONS) == []


@pytest.mark.parametrize(
    ("key", "token"),
    [
        pytest.param("cart%2F881", "token-a", id="percent"),
        pytest.param(VISIBLE_ASCII.decode(), "token-a", id="every character"),
        pytest.param("cart:1", "token-c", id="client id"),
    ],
)
def test_a_charged_order_is_settled_as_paid(db: Database, desk: Desk, key: str, token: str) -> None:
    placed = desk.place(key, token)
    look_alikes = sorted({("token-b", key), (token, unquote(key))} - {(token, key)})
    others = [desk.place(other, owner, charged=False) for owner, other in look_alikes]

    assert desk.run() == Counts(paid=1, still_unknown=len(others))

    assert sorted(desk.asked) == sorted(each.payment_key for each in [placed, *others])
    assert_outcome(db, placed, "paid", "ch_1")
    for other in others:
        assert_outcome(db, other, "payment_unknown")


@pytest.mark.parametrize(
    ("age", "settings"),
    [
        pytest.param(70, {}, id="by default"),
        pytest.param(20, {"no_charge_after_s": 10}, id="by a shorter setting"),
    ],
)
def test_an_order_never_charged_is_settled_as_not_paid(
    db: Database, provider: Provider, desk: Desk, age: float, settings: Settings
) -> None:
    placed = desk.place("cart%2F881", charged=False)
    set_age(db, "payment_reconciliations", "opened_at", age, placed)

    assert desk.run(**settings) == Counts(not_paid=1)

    assert desk.asked == [placed.payment_key]
    assert provider.charges == {}
    assert_outcome(db, placed, "payment_failed")


@pytest.mark.parametrize(
    ("age", "settings", "arrives"),
    [
        pytest.param(45, {}, True, id="by default, and it arrives later"),
        pytest.param(300, {"no_charge_after_s": 600}, False, id="by a longer setting"),
    ],
)
def test_no_charge_on_record_is_not_proof_too_early(
    db: Database, provider: Provider, desk: Desk, age: float, settings: Settings, arrives: bool
) -> None:
    placed = desk.place(charged=False)
    set_age(db, "orders", "placed_at", 2 * HOUR, placed)
    set_age(db, "payment_reconciliations", "opened_at", age, placed)

    assert desk.run(**settings) == Counts(still_unknown=1)

    assert desk.asked == [placed.payment_key]
    assert_outcome(db, placed, "payment_unknown")

    if arrives:
        provider.charges[placed.payment_key] = {"charge_id": "ch_9", **CHARGE}
        assert desk.run(**settings) == Counts(paid=1)
        assert_outcome(db, placed, "paid", "ch_9")
    else:
        opened_long_ago(db, placed)
        assert desk.run(**settings) == Counts(not_paid=1)
        assert_outcome(db, placed, "payment_failed")


def test_paystub_down_leaves_the_order_unknown(db: Database, desk: Desk, stopped_url: str) -> None:
    charged, not_charged = desk.place("key-1"), desk.place("key-2", charged=False)
    opened_long_ago(db, charged, not_charged)

    assert desk.run(url=stopped_url) == Counts(still_unknown=2)

    assert_outcome(db, charged, "payment_unknown")
    assert_outcome(db, not_charged, "payment_unknown")

    assert desk.run() == Counts(paid=1, not_paid=1)
    assert_outcome(db, charged, "paid", "ch_1")
    assert_outcome(db, not_charged, "payment_failed")


@pytest.mark.parametrize(
    "answers",
    [
        pytest.param(
            {
                "amount": JSONResponse({"charge_id": "ch_9", **CHARGE, "amount_minor": 1}),
                "currency": JSONResponse({"charge_id": "ch_9", **CHARGE, "currency": "USD"}),
            },
            id="another charge",
        ),
        pytest.param(
            {
                "no-charge-id": JSONResponse(CHARGE),
                "not-an-object": JSONResponse([]),
                "not-json": HTMLResponse("<p>ok</p>"),
            },
            id="not a charge",
        ),
        pytest.param({str(code): status(code) for code in [400, 410, 429, 500]}, id="status"),
        pytest.param({"timeout": silence, "broken": broken_connection}, id="no answer"),
    ],
)
def test_an_unclear_answer_leaves_the_order_unknown(
    db: Database, provider: Provider, desk: Desk, answers: dict[str, ASGIApp]
) -> None:
    placed = [desk.place(key, charged=False) for key in answers]
    opened_long_ago(db, *placed)
    provider.lookups = list(answers.values())

    assert desk.run(read_timeout=0.25) == Counts(still_unknown=len(placed))

    assert sorted(desk.asked) == sorted(each.payment_key for each in placed)
    for each in placed:
        assert_outcome(db, each, "payment_unknown")


def test_the_evidence_is_recorded_on_every_check(
    db: Database, provider: Provider, desk: Desk, stopped_url: str
) -> None:
    placed = [desk.place("key-1"), desk.place("key-2", charged=False)]
    checks: list[tuple[list[ASGIApp], str, str]] = [
        ([status(500)] * 2, provider.url, "500"),
        ([silence] * 2, provider.url, "timeout"),
        ([], stopped_url, "connecterror"),
        ([status(404)] * 2, provider.url, "404"),
    ]

    for lookups, url, expected in checks:
        provider.lookups = list(lookups)
        [(before,)] = rows(db, "SELECT now()")
        assert desk.run(url=url, read_timeout=0.15) == Counts(still_unknown=2)
        for evidence, checked_at, settled_at, after in rows(db, CHECKS):
            assert expected in evidence.lower()
            assert before <= checked_at <= after
            assert settled_at is None

    opened_long_ago(db, *placed)
    [(before,)] = rows(db, "SELECT now()")
    assert desk.run() == Counts(paid=1, not_paid=1)
    paid, not_paid = rows(db, CHECKS)
    assert "200" in paid[0]
    assert "ch_1" in paid[0]
    assert "404" in not_paid[0]
    for _, checked_at, settled_at, after in [paid, not_paid]:
        assert before <= checked_at <= after
        assert before <= settled_at <= after


def test_a_second_run_changes_nothing(db: Database, provider: Provider, desk: Desk) -> None:
    paid, not_paid = desk.place("key-1"), desk.place("key-2", charged=False)
    opened_long_ago(db, paid, not_paid)
    assert desk.run() == Counts(paid=1, not_paid=1)
    assert_outcome(db, paid, "paid", "ch_1")
    assert_outcome(db, not_paid, "payment_failed")
    asked = desk.asked
    set_age(db, "orders", "placed_at", 2 * HOUR, paid, not_paid)
    set_age(db, "payment_reconciliations", "checked_at", HOUR, paid, not_paid)
    before = rows(db, EVERYTHING)
    provider.charges[not_paid.payment_key] = provider.charges.pop(paid.payment_key)

    for _ in range(2):
        assert desk.run() == Counts()

    assert desk.asked == asked
    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize("held_while", ["taking over", "claiming", "asking"])
def test_two_runs_at_once_never_process_the_same_order(
    dsn: str, db: Database, provider: Provider, desk: Desk, held_while: str
) -> None:
    leave = desk.abandon if held_while == "taking over" else desk.place
    placed = [leave(f"key-{n}") for n in range(3)]
    held = desk.hold()

    def blocked() -> int:
        [(count,)] = rows(db, BLOCKED)
        return int(count)

    with psycopg.connect(dsn) as gate:
        if held_while == "asking":
            provider.lookups = [held]
        else:
            db.execute(THE_FIRST_WAITS)
            db.execute(WAITING_PLACES[held_while])
            gate.execute("LOCK TABLE gate IN EXCLUSIVE MODE")
        first = desk.start(lambda: desk.run(limit=2))
        wait_until(
            lambda: first.done() or held.arrived.is_set() or blocked() == 1, "the first run is held"
        )
        assert not first.done(), first.result()

        second = desk.start(desk.run)
        wait_until(
            lambda: second.done() or (held_while == "taking over" and blocked() == 2),
            "the second run is through",
        )
        assert not first.done()
        if held_while == "asking":
            assert second.result() == Counts(paid=1)
            assert len(desk.asked) == 2
        gate.rollback()
        held.released.set()
        reports = [first.result(timeout=5), second.result(timeout=5)]

    reports.append(desk.run())
    assert sum(report.paid for report in reports) == 3
    assert all(report == Counts(paid=report.paid) for report in reports)
    assert sorted(desk.asked) == [each.payment_key for each in placed]
    for number, each in enumerate(placed, start=1):
        assert_outcome(db, each, "paid", f"ch_{number}")


@pytest.mark.parametrize(
    ("charged", "age", "settings"),
    [
        pytest.param(True, 70, {}, id="charged"),
        pytest.param(False, 70, {}, id="never charged"),
        pytest.param(True, 20, {"abandoned_after_s": 10}, id="by a shorter setting"),
    ],
)
def test_an_abandoned_order_is_taken_over_and_settled(
    db: Database, desk: Desk, charged: bool, age: float, settings: Settings
) -> None:
    placed = desk.abandon("cart%2F881", charged=charged, age=age)
    others = [desk.abandon("cart/881", age=0), desk.abandon("cart%2F881", "token-b", age=0)]
    assert post(desk.client, order(), placed.key.encode()).status_code == 409

    if not charged:
        assert desk.run(**settings) == Counts(still_unknown=1)
        assert_outcome(db, placed, "payment_unknown")
        repeat = post(desk.client, order(), placed.key.encode())
        assert repeat.status_code == 202
        assert repeat.json() == {"order_id": placed.order_id, "status": "payment_unknown"}
        opened_long_ago(db, placed)

    assert desk.run(**settings) == Counts(paid=int(charged), not_paid=int(not charged))

    assert set(desk.asked) == {placed.payment_key}
    if charged:
        assert_outcome(db, placed, "paid", "ch_1")
    else:
        assert_outcome(db, placed, "payment_failed")
    for other in others:
        assert_pending(db, other)


@pytest.mark.parametrize(
    ("age", "settings"),
    [
        pytest.param(45, {}, id="by default"),
        pytest.param(300, {"abandoned_after_s": 600}, id="by a longer setting"),
    ],
)
def test_an_order_still_being_paid_for_is_left_alone(
    db: Database, provider: Provider, desk: Desk, age: float, settings: Settings
) -> None:
    db.execute(
        "INSERT INTO orders (client_id, book_id, quantity, placed_at)"
        " VALUES ('client-b', 'sicp-2e', 1, now() - interval '1 day')"
    )
    held = desk.hold()
    provider.posts = [held]
    reply = desk.start(lambda: post(desk.client, order()))
    assert held.arrived.wait(timeout=4), "the shop did not call PayStub"
    provider.calls.clear()
    db.execute(
        "UPDATE orders SET placed_at = now() - make_interval(secs => %s) WHERE client_id = %s",
        (age, "client-a"),
    )
    before = rows(db, EVERYTHING)

    assert desk.run(**settings) == Counts()

    assert desk.asked == []
    assert rows(db, EVERYTHING) == before
    held.released.set()
    assert reply.result(timeout=5).status_code == 201
    before = rows(db, EVERYTHING)
    assert desk.run(abandoned_after_s=0) == Counts()
    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize(
    ("charged", "runs", "late_posts", "late_lookups", "outcome"),
    [
        pytest.param(False, 1, [paystub_app], [], "payment_unknown", id="unknown, then charged"),
        pytest.param(
            False, 1, [status(504)] * 3, [], "payment_unknown", id="unknown to the shop as well"
        ),
        pytest.param(True, 1, [paystub_app], [], "paid", id="paid, and the shop agrees"),
        pytest.param(
            True, 1, [status(504)] * 3, [status(500)] * 3, "paid", id="paid, unknown to the shop"
        ),
        pytest.param(False, 2, [paystub_app], [], "payment_failed", id="not paid, then charged"),
    ],
)
def test_a_shop_that_finishes_late_changes_nothing(
    db: Database,
    provider: Provider,
    desk: Desk,
    charged: bool,
    runs: int,
    late_posts: list[ASGIApp],
    late_lookups: list[ASGIApp],
    outcome: str,
) -> None:
    held = desk.hold(late_posts[0])
    provider.posts = [held, *late_posts[1:]]
    late = desk.start(lambda: post(desk.client, order()))
    assert held.arrived.wait(timeout=4), "the shop did not call PayStub"
    placed = desk.left_behind("key-1", "token-a", "payment_pending")
    set_age(db, "orders", "placed_at", 120, placed)
    if charged:
        provider.charges[placed.payment_key] = {"charge_id": "ch_1", **CHARGE}
    for _ in range(runs):
        desk.run()
        opened_long_ago(db, placed)
    assert_outcome(db, placed, outcome, "ch_1" if outcome == "paid" else None)
    before = rows(db, EVERYTHING)
    provider.lookups = list(late_lookups)

    assert not late.done()
    held.released.set()
    reply = late.result(timeout=5)

    assert rows(db, EVERYTHING) == before
    assert reply.status_code == ANSWER_CODES[outcome]
    assert reply.json() == {"order_id": placed.order_id, "status": outcome}
    assert post(desk.client, order()).content == reply.content


@pytest.mark.parametrize(
    ("key", "charged", "code", "outcome"),
    [
        pytest.param("cart%2F881", True, 201, "paid", id="paid"),
        pytest.param("cart-881-1", False, 402, "payment_failed", id="not paid"),
    ],
)
def test_a_repeat_after_the_settlement_gets_the_new_answer(
    db: Database, provider: Provider, desk: Desk, key: str, charged: bool, code: int, outcome: str
) -> None:
    placed = desk.place(key, charged=charged)
    opened_long_ago(db, placed)
    assert post(desk.client, order(), key.encode()).status_code == 202
    desk.run()
    provider.calls.clear()
    before = rows(db, EVERYTHING)

    repeats = [post(shop, order(), key.encode()) for shop in [desk.client, desk.shop.open()]]

    assert [repeat.status_code for repeat in repeats] == [code] * 2
    assert repeats[0].json() == {"order_id": placed.order_id, "status": outcome}
    assert repeats[1].content == repeats[0].content
    assert provider.calls == []
    assert rows(db, EVERYTHING) == before


def test_no_connection_is_open_while_asking_paystub(
    db: Database, provider: Provider, desk: Desk
) -> None:
    placed = [desk.place("key-1"), desk.place("key-2", charged=False), desk.abandon("key-3")]
    seen: list[list[TupleRow]] = []

    def look(method: str) -> None:
        give_up = time.monotonic() + 1
        while (connections := rows(db, CONNECTIONS)) and time.monotonic() < give_up:
            time.sleep(0.01)
        seen.append(connections)

    provider.during = look

    assert desk.run() == Counts(paid=2, still_unknown=1)

    assert sorted(desk.asked) == [each.payment_key for each in placed]
    assert seen == [[], [], []]


def test_the_claims_of_a_dead_run_lapse(
    dsn: str, db: Database, provider: Provider, desk: Desk
) -> None:
    import_module("training.day03.reconciler")
    placed = [desk.place("key-1"), desk.abandon("key-2")]
    held = desk.hold()
    provider.lookups = [held]
    process = subprocess.Popen([sys.executable, "-c", ONE_RUN, dsn, provider.url])
    try:
        wait_until(
            lambda: held.arrived.is_set() or process.poll() is not None, "the run asks PayStub"
        )
        assert process.poll() is None, "the run ended early"
    finally:
        process.kill()
        process.wait(timeout=5)
        held.released.set()
    assert rows(db, CLAIMS) == [(True, True, True)] * 2
    assert rows(db, CONTRADICTIONS) == []
    before = rows(db, EVERYTHING)
    asked = desk.asked

    assert desk.run() == Counts()

    assert desk.asked == asked
    assert rows(db, EVERYTHING) == before

    let_claim_lapse(db, *placed)
    assert desk.run() == Counts(paid=2)
    assert_outcome(db, placed[0], "paid", "ch_1")
    assert_outcome(db, placed[1], "paid", "ch_2")


@pytest.mark.parametrize(
    ("late_answer", "on_record", "second_is_held", "outcome"),
    [
        pytest.param(status(404), CHARGE, False, "paid", id="settled as paid"),
        pytest.param(
            JSONResponse({"charge_id": "ch_9", **CHARGE}),
            None,
            False,
            "payment_failed",
            id="settled as not paid",
        ),
        pytest.param(
            JSONResponse({"charge_id": "ch_9", **CHARGE}),
            {**CHARGE, "amount_minor": 1},
            False,
            "payment_unknown",
            id="left unknown",
        ),
        pytest.param(status(404), CHARGE, True, "paid", id="still in the other run"),
    ],
)
def test_a_run_that_lost_its_claim_records_nothing(
    db: Database,
    provider: Provider,
    desk: Desk,
    late_answer: ASGIApp,
    on_record: dict[str, object] | None,
    second_is_held: bool,
    outcome: str,
) -> None:
    placed = {each.payment_key: each for each in [desk.place("key-1"), desk.place("key-2")]}
    opened_long_ago(db, *placed.values())
    held = desk.hold(late_answer)
    provider.lookups = [held]
    first = desk.start(desk.run)
    wait_until(lambda: first.done() or held.arrived.is_set(), "the first run asks PayStub")
    assert not first.done(), first.result()
    lost = placed.pop(desk.asked[0])
    [kept] = placed.values()
    let_claim_lapse(db, lost)
    provider.charges.pop(lost.payment_key)
    if on_record is not None:
        provider.charges[lost.payment_key] = {"charge_id": "ch_7", **on_record}

    held_too = desk.hold()
    if second_is_held:
        provider.lookups = [held_too]
    second = desk.start(desk.run)
    wait_until(lambda: second.done() or held_too.arrived.is_set(), "the second run has the order")
    assert second.done() is not second_is_held
    before = everything_about(db, lost)

    assert not first.done()
    held.released.set()
    assert first.result(timeout=5) == Counts(paid=1)

    assert everything_about(db, lost) == before
    held_too.released.set()
    assert second.result(timeout=5) == Counts(
        paid=int(outcome == "paid"),
        not_paid=int(outcome == "payment_failed"),
        still_unknown=int(outcome == "payment_unknown"),
    )
    assert_outcome(db, lost, outcome, "ch_7" if outcome == "paid" else None)
    assert_outcome(db, kept, "paid", f"ch_{kept.key[-1]}")


def test_an_order_that_cannot_be_settled_does_not_block_the_others(
    db: Database, provider: Provider, desk: Desk
) -> None:
    placed = [desk.place(f"key-{n}") for n in range(6)]
    good = placed[2:4]
    stuck = [each for each in placed if each not in good]
    for each in stuck:
        provider.charges[each.payment_key]["amount_minor"] = 1

    reports = [desk.run(limit=2) for _ in range(3)]

    assert sorted(desk.asked) == [each.payment_key for each in placed]
    assert [sum(report) for report in reports] == [2, 2, 2]
    assert sum(report.paid for report in reports) == 2
    assert_outcome(db, good[0], "paid", "ch_3")
    assert_outcome(db, good[1], "paid", "ch_4")

    provider.calls.clear()
    for age, each in zip([2, 4, 1, 3], stuck, strict=True):
        set_age(db, "payment_reconciliations", "checked_at", age * HOUR, each)
    late = desk.place("key-9")
    for _ in range(5):
        desk.run(limit=1)

    expected = [late, stuck[1], stuck[3], stuck[0], stuck[2]]
    assert desk.asked == [each.payment_key for each in expected]
    assert_outcome(db, late, "paid", "ch_7")
    for each in stuck:
        assert_outcome(db, each, "payment_unknown")


@pytest.mark.parametrize(
    ("abandoned", "charged", "broken"),
    [
        pytest.param(
            False,
            True,
            "CREATE TRIGGER broken BEFORE UPDATE ON orders"
            " FOR EACH ROW WHEN (NEW.status = 'paid') EXECUTE FUNCTION fail()",
            id="at a paid order",
        ),
        pytest.param(
            False,
            False,
            "CREATE TRIGGER broken BEFORE UPDATE ON orders"
            " FOR EACH ROW WHEN (NEW.status = 'payment_failed') EXECUTE FUNCTION fail()",
            id="at an order that is not paid",
        ),
        pytest.param(
            False,
            True,
            "CREATE TRIGGER broken BEFORE UPDATE ON payment_reconciliations"
            " FOR EACH ROW WHEN (NEW.settled_at IS NOT NULL) EXECUTE FUNCTION fail()",
            id="at the reconciliation",
        ),
        pytest.param(
            False,
            True,
            "CREATE TRIGGER broken BEFORE INSERT OR UPDATE ON idempotency_keys"
            " FOR EACH ROW WHEN (NEW.response_code = 201) EXECUTE FUNCTION fail()",
            id="at the answer",
        ),
        pytest.param(
            False,
            True,
            "CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON orders"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
            " WHEN (NEW.status = 'paid') EXECUTE FUNCTION fail()",
            id="at the commit",
        ),
        pytest.param(
            True,
            True,
            "CREATE TRIGGER broken BEFORE INSERT ON payment_reconciliations"
            " FOR EACH ROW EXECUTE FUNCTION fail()",
            id="at the reconciliation of an abandoned order",
        ),
        pytest.param(
            True,
            True,
            "CREATE TRIGGER broken BEFORE INSERT OR UPDATE ON idempotency_keys"
            " FOR EACH ROW WHEN (NEW.response_code = 202) EXECUTE FUNCTION fail()",
            id="at the answer of an abandoned order",
        ),
    ],
)
def test_a_failure_to_record_changes_nothing(
    db: Database, desk: Desk, abandoned: bool, charged: bool, broken: LiteralString
) -> None:
    placed = desk.abandon() if abandoned else desk.place(charged=charged)
    opened_long_ago(db, placed)
    before = rows(db, EVERYTHING_BUT_CLAIMS_AND_CHECKS)
    db.execute(FAIL)
    db.execute(broken)

    with suppress(Exception):
        desk.run()

    assert rows(db, "SELECT is_called FROM failures") == [(True,)]
    assert rows(db, EVERYTHING_BUT_CLAIMS_AND_CHECKS) == before
    assert rows(db, CONTRADICTIONS) == []

    db.execute("DROP FUNCTION fail() CASCADE")
    db.execute(
        "UPDATE payment_reconciliations SET claimed_until = now() - interval '1 second'"
        " WHERE claim_id IS NOT NULL"
    )
    assert desk.run() == Counts(paid=int(charged), not_paid=int(not charged))
    assert_outcome(db, placed, "paid" if charged else "payment_failed", "ch_1" if charged else None)


@pytest.mark.parametrize(
    ("amount_minor", "outcome"),
    [
        pytest.param(49_900, "paid", id="settled by the other run"),
        pytest.param(1, "payment_unknown", id="left unknown by the other run"),
    ],
)
def test_a_run_does_not_ask_about_an_order_it_has_lost(
    db: Database, provider: Provider, desk: Desk, amount_minor: int, outcome: str
) -> None:
    placed = {each.payment_key: each for each in [desk.place(f"key-{n}") for n in range(1, 4)]}
    held = desk.hold()
    provider.lookups = [held]
    first = desk.start(desk.run)
    wait_until(lambda: first.done() or held.arrived.is_set(), "the first run asks PayStub")
    assert not first.done(), first.result()
    in_flight = placed.pop(desk.asked[0])
    lost, kept = placed.values()
    let_claim_lapse(db, lost)
    provider.charges[lost.payment_key]["amount_minor"] = amount_minor

    assert desk.run() == Counts(
        paid=int(outcome == "paid"), still_unknown=int(outcome == "payment_unknown")
    )

    assert desk.asked == [in_flight.payment_key, lost.payment_key]
    before = everything_about(db, lost)
    set_age(db, "payment_reconciliations", "claimed_until", -30, kept)
    renewals: list[TupleRow] = []

    def look(method: str) -> None:
        renewals.extend(db.execute(RENEWAL, (kept.order_id,)).fetchall())

    provider.during = look
    assert not first.done()
    held.released.set()

    assert first.result(timeout=5) == Counts(paid=2)
    assert desk.asked == [each.payment_key for each in [in_flight, lost, kept]]
    assert renewals == [(True, True, True, True)]
    assert everything_about(db, lost) == before
    assert_outcome(db, lost, outcome, f"ch_{lost.key[-1]}" if outcome == "paid" else None)
    for each in [in_flight, kept]:
        assert_outcome(db, each, "paid", f"ch_{each.key[-1]}")


def test_an_order_that_cannot_be_recorded_does_not_block_the_others(
    db: Database, desk: Desk, caplog: pytest.LogCaptureFixture
) -> None:
    placed = [desk.place(f"key-{n}") for n in range(1, 4)]
    placed += [desk.abandon(f"key-{n}") for n in range(4, 7)]
    refused, not_taken_over = placed[1], placed[4]
    others = [each for each in placed if each not in (refused, not_taken_over)]
    db.execute(FAIL)
    db.execute(
        "CREATE CONSTRAINT TRIGGER refuses_to_settle AFTER UPDATE ON orders"
        " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
        " WHEN (NEW.payment_key = 'client-a:key-2' AND NEW.status = 'paid')"
        " EXECUTE FUNCTION fail()"
    )
    db.execute(
        "CREATE TRIGGER refuses_to_take_over BEFORE UPDATE ON orders FOR EACH ROW"
        " WHEN (NEW.payment_key = 'client-a:key-5' AND NEW.status = 'payment_unknown')"
        " EXECUTE FUNCTION fail()"
    )
    caplog.clear()

    assert desk.run() == Counts(paid=4, still_unknown=1)

    assert len([record for record in caplog.records if record.levelno == logging.ERROR]) >= 2
    assert sorted(desk.asked) == sorted(each.payment_key for each in [refused, *others])
    for each in others:
        assert_outcome(db, each, "paid", f"ch_{each.key[-1]}")
    assert_pending(db, not_taken_over)

    asked = desk.asked
    assert desk.run() == Counts()
    assert desk.asked == asked

    later = [desk.place("key-7"), desk.place("key-8")]
    reports: list[Counts] = []
    for _ in range(3):
        let_claim_lapse(db, refused)
        reports.append(desk.run(limit=1))
    assert reports == [Counts(paid=1), Counts(paid=1), Counts(still_unknown=1)]
    assert sorted(desk.asked[:2]) == [each.payment_key for each in later]
    assert desk.asked[2:] == [refused.payment_key]

    db.execute("DROP FUNCTION fail() CASCADE")
    let_claim_lapse(db, refused)
    assert desk.run() == Counts(paid=2)
    assert_outcome(db, refused, "paid", "ch_2")
    assert_outcome(db, not_taken_over, "paid", "ch_5")


@pytest.mark.parametrize(
    ("charged", "late_post", "outcome", "logged"),
    [
        pytest.param(False, paystub_app, "payment_failed", True, id="not paid, then charged"),
        pytest.param(False, status(400), "payment_failed", False, id="not paid, and not charged"),
        pytest.param(True, paystub_app, "paid", False, id="paid"),
    ],
)
def test_a_late_charge_on_an_order_settled_as_not_paid_is_logged(
    db: Database,
    provider: Provider,
    desk: Desk,
    caplog: pytest.LogCaptureFixture,
    charged: bool,
    late_post: ASGIApp,
    outcome: str,
    logged: bool,
) -> None:
    db.execute("ALTER TABLE orders ALTER COLUMN order_id RESTART WITH 7041")
    held = desk.hold(late_post)
    provider.posts = [held]
    late = desk.start(lambda: post(desk.client, order()))
    assert held.arrived.wait(timeout=4), "the shop did not call PayStub"
    placed = desk.left_behind("key-1", "token-a", "payment_pending")
    assert placed.order_id == 7041
    set_age(db, "orders", "placed_at", 120, placed)
    if charged:
        provider.charges[placed.payment_key] = {"charge_id": "ch_1", **CHARGE}
    for _ in range(2):
        desk.run()
        opened_long_ago(db, placed)
    assert_outcome(db, placed, outcome, "ch_1" if charged else None)
    caplog.clear()

    assert not late.done()
    held.released.set()
    assert late.result(timeout=5).status_code == ANSWER_CODES[outcome]

    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    about_the_order = [message for message in errors if "7041" in message]
    if logged:
        assert any("ch_1" in message for message in about_the_order)
    else:
        assert about_the_order == []


@pytest.mark.parametrize(
    "timeout",
    [
        pytest.param(httpx.Timeout(None), id="none at all"),
        pytest.param(httpx.Timeout(5, connect=None), id="connect"),
        pytest.param(httpx.Timeout(5, read=None), id="read"),
        pytest.param(httpx.Timeout(5, write=None), id="write"),
        pytest.param(httpx.Timeout(5, pool=None), id="pool"),
    ],
)
def test_a_paystub_client_without_a_timeout_is_refused(
    base_dsn: str, timeout: httpx.Timeout
) -> None:
    from training.day03.reconciler import reconcile

    with (
        httpx.Client(base_url="http://127.0.0.1:9", timeout=timeout, verify=False) as client,
        pytest.raises(ValueError),
    ):
        reconcile(base_dsn, client)
