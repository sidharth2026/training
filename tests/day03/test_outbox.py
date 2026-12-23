"""A3.6: every final order is announced, and its stock is reserved once, whatever dies."""

from __future__ import annotations

import logging
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Container, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from typing import TYPE_CHECKING, Any, LiteralString

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from psycopg.errors import UniqueViolation
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from tests.day03.test_checkout import (
    CHARGE,
    CLIENTS,
    EVERYTHING,
    ORDERS,
    Database,
    Provider,
    order,
    post,
    race,
    rows,
    serving,
    status,
)
from tests.day03.test_reconciler import (
    EVERYTHING_BUT_CLAIMS_AND_CHECKS,
    FAIL,
    THE_FIRST_WAITS,
    Counts,
    Desk,
    let_claim_lapse,
    opened_long_ago,
    set_age,
)
from training.day03.paystub import app as paystub_app

if TYPE_CHECKING:
    from training.day03.broker import Broker, Event, Message

DIED = 70
ADDRESS = "12 MG Road\nBengaluru 560001"

EVENTS: LiteralString = """
    SELECT type, payload, published_at IS NOT NULL FROM outbox ORDER BY position
"""
SENT: LiteralString = """
    SELECT event_id, published_at IS NOT NULL FROM outbox ORDER BY position
"""
MESSAGES: LiteralString = """
    SELECT event_id, acknowledged_at IS NOT NULL FROM broker_messages ORDER BY message_id
"""
MESSAGE_IDS: LiteralString = """
    SELECT message_id FROM broker_messages ORDER BY message_id
"""
INBOX: LiteralString = """
    SELECT event_id FROM inbox ORDER BY event_id
"""
STOCK: LiteralString = """
    SELECT book_id, on_hand, reserved FROM stock ORDER BY book_id
"""
RESERVATIONS: LiteralString = """
    SELECT order_id, book_id, quantity, status FROM stock_reservations ORDER BY order_id
"""
OUTBOX: LiteralString = """
    SELECT 'event', e::text FROM outbox e ORDER BY e.position
"""
WAREHOUSE: LiteralString = """
    SELECT 'inbox', i::text FROM inbox i
    UNION ALL
    SELECT 'stock', s::text FROM stock s
    UNION ALL
    SELECT 'reservation', r::text FROM stock_reservations r
    ORDER BY 1, 2
"""
BROKER: LiteralString = """
    SELECT 'message', m::text FROM broker_messages m ORDER BY m.message_id
"""
WAITING: LiteralString = """
    SELECT count(*) FROM pg_stat_activity
    WHERE application_name IN (current_schema(), current_schema() || '-victim')
      AND wait_event_type = 'Lock'
"""
VICTIMS: LiteralString = """
    SELECT count(*) FROM pg_stat_activity WHERE application_name = current_schema() || '-victim'
"""
WAITS: dict[str, LiteralString] = {
    "at the event": "CREATE TRIGGER waits BEFORE INSERT ON outbox"
    " FOR EACH ROW EXECUTE FUNCTION wait_if_first()",
    "at the commit": "CREATE CONSTRAINT TRIGGER waits AFTER INSERT ON orders"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wait_if_first()",
    "at the stock": "CREATE TRIGGER waits BEFORE UPDATE ON stock"
    " FOR EACH ROW EXECUTE FUNCTION wait_if_first()",
}
BREAKS_THE_ORDER: dict[str, LiteralString] = {
    "at the event": "CREATE TRIGGER broken BEFORE INSERT ON outbox"
    " FOR EACH ROW EXECUTE FUNCTION fail()",
    "at the commit": "CREATE CONSTRAINT TRIGGER broken AFTER INSERT OR UPDATE ON orders"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
    " WHEN (NEW.status IN ('placed', 'paid')) EXECUTE FUNCTION fail()",
}
BREAKS_THE_RESERVATION: dict[str, LiteralString] = {
    "at the inbox": "CREATE TRIGGER broken BEFORE INSERT ON inbox"
    " FOR EACH ROW EXECUTE FUNCTION fail()",
    "at the commit": "CREATE CONSTRAINT TRIGGER broken AFTER INSERT ON stock_reservations"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail()",
}
VICTIM = f"""
import os
import sys

from training.day03.broker import TableBroker
from training.day03.outbox import relay
from training.day03.warehouse import consume


class DyingBroker:
    def __init__(self, broker):
        self.broker = broker

    def publish(self, event):
        self.broker.publish(event)
        os._exit({DIED})

    def receive(self, limit):
        return self.broker.receive(limit)

    def acknowledge(self, message_id):
        os._exit({DIED})


work = {{"relay": relay, "consume": consume}}[sys.argv[1]]
work(sys.argv[2], DyingBroker(TableBroker(sys.argv[2])))
"""


class Outage(Exception):
    pass


def ignore(_: object) -> None:
    pass


class Watched:
    def __init__(
        self,
        broker: Broker,
        *,
        publishing: Callable[[Event], None] = ignore,
        published: Callable[[Event], None] = ignore,
        acknowledging: Callable[[Message], None] = ignore,
        shows: Container[int] | None = None,
    ) -> None:
        self.broker = broker
        self.publishing = publishing
        self.published = published
        self.acknowledging = acknowledging
        self.shows = shows
        self.received: dict[int, Message] = {}
        self.calls = 0

    def count(self) -> None:
        self.calls += 1
        if self.calls > 50:
            raise RuntimeError("the run does not stop")

    def publish(self, event: Event) -> None:
        self.count()
        self.publishing(event)
        self.broker.publish(event)
        self.published(event)

    def receive(self, limit: int) -> list[Message]:
        self.count()
        messages = [
            message
            for message in self.broker.receive(limit)
            if self.shows is None or message.message_id in self.shows
        ]
        self.received.update({message.message_id: message for message in messages})
        return messages

    def acknowledge(self, message_id: int) -> None:
        self.count()
        self.acknowledging(self.received[message_id])
        self.broker.acknowledge(message_id)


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
        conn.execute("ALTER TABLE orders ALTER COLUMN order_id RESTART WITH 7041")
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
def pool() -> Iterator[ThreadPoolExecutor]:
    pool = ThreadPoolExecutor(max_workers=10)
    try:
        yield pool
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def table_broker(dsn: str) -> Broker:
    from training.day03.broker import TableBroker

    return TableBroker(dsn)


def run_relay(dsn: str, broker: Broker | None = None, limit: int = 100) -> int:
    from training.day03.outbox import relay

    return relay(dsn, broker or Watched(table_broker(dsn)), limit=limit)


def run_consumer(dsn: str, broker: Broker | None = None) -> int:
    from training.day03.warehouse import consume

    return consume(dsn, broker or Watched(table_broker(dsn)))


def open_first_shop(dsn: str) -> TestClient:
    from training.day03.orders import create_app

    return TestClient(create_app(dsn, CLIENTS), raise_server_exceptions=False)


def details(order_id: int, book_id: str = "sicp-2e", quantity: int = 1) -> dict[str, Any]:
    return {"order_id": order_id, "book_id": book_id, "quantity": quantity}


def unsent(order_id: int, quantity: int = 1) -> TupleRow:
    return ("order_placed", details(order_id, quantity=quantity), False)


def write_event(db: Database, payload: dict[str, Any], kind: str = "order_placed") -> Event:
    from training.day03.broker import Event

    [(event_id,)] = db.execute(
        "INSERT INTO outbox (type, payload) VALUES (%s, %s) RETURNING event_id",
        (kind, Jsonb(payload)),
    ).fetchall()
    return Event(event_id, kind, payload)


def deliver(
    db: Database,
    payload: dict[str, Any],
    kind: str = "order_placed",
    event_id: uuid.UUID | None = None,
) -> uuid.UUID:
    event_id = event_id or uuid.uuid4()
    db.execute(
        "INSERT INTO broker_messages (event_id, type, payload) VALUES (%s, %s, %s)",
        (event_id, kind, Jsonb(payload)),
    )
    return event_id


def put_in_stock(db: Database, book_id: str, on_hand: int, reserved: int = 0) -> None:
    db.execute(
        "INSERT INTO stock (book_id, on_hand, reserved) VALUES (%s, %s, %s)",
        (book_id, on_hand, reserved),
    )


def everything(db: Database) -> list[TupleRow]:
    return [row for query in [EVERYTHING, OUTBOX, BROKER, WAREHOUSE] for row in rows(db, query)]


def is_sent(db: Database) -> list[bool]:
    return [sent for _, sent in rows(db, SENT)]


def is_acknowledged(db: Database) -> list[bool]:
    return [acknowledged for _, acknowledged in rows(db, MESSAGES)]


@contextmanager
def holding_the_first(dsn: str, db: Database, place: str) -> Iterator[Database]:
    db.execute(THE_FIRST_WAITS)
    db.execute(WAITS[place])
    with psycopg.connect(dsn) as gate:
        gate.execute("LOCK TABLE gate IN EXCLUSIVE MODE")
        yield gate


def wait_for_locks(db: Database, count: int, has_ended: Callable[[], bool]) -> None:
    give_up = time.monotonic() + 5
    while rows(db, WAITING) != [(count,)]:
        assert not has_ended(), "it ended while it should have been waiting for a lock"
        assert time.monotonic() < give_up, f"there were never {count} waiting for a lock"


def any_done[T](futures: list[Future[T]]) -> Callable[[], bool]:
    return lambda: any(future.done() for future in futures)


def start_victim(dsn: str, db: Database, work: str) -> subprocess.Popen[bytes]:
    [(schema,)] = rows(db, "SELECT current_schema()")
    victim_dsn = make_conninfo(dsn, application_name=f"{schema}-victim")
    return subprocess.Popen([sys.executable, "-c", VICTIM, work, victim_dsn])


def bury(db: Database, process: subprocess.Popen[bytes], expected: int) -> None:
    try:
        assert process.wait(timeout=8) == expected
    finally:
        process.kill()
        process.wait(timeout=5)
    give_up = time.monotonic() + 5
    while rows(db, VICTIMS) != [(0,)]:
        assert time.monotonic() < give_up, "the connections of the dead process stayed open"


@pytest.mark.parametrize("held", ["at the event", "at the commit"])
def test_a_placed_order_and_its_event_are_written_together(
    dsn: str, db: Database, pool: ThreadPoolExecutor, held: str
) -> None:
    client = open_first_shop(dsn)

    with holding_the_first(dsn, db, held) as gate:
        reply = pool.submit(post, client, order(quantity=3))
        wait_for_locks(db, 1, reply.done)
        assert everything(db) == []
        gate.rollback()

    answer = reply.result(timeout=5)
    assert answer.status_code == 201
    order_id = answer.json()["order_id"]
    assert rows(db, ORDERS) == [(order_id, "placed", None)]
    assert rows(db, EVENTS) == [unsent(order_id, quantity=3)]


def change_the_address(desk: Desk, order_id: int) -> None:
    url = f"/orders/{order_id}"
    headers = {"Authorization": "Bearer token-a"}
    current: httpx.Response = desk.client.get(url, headers=headers)
    changed: httpx.Response = desk.client.patch(
        url, headers={**headers, "If-Match": current.headers["ETag"]}, json={"address": ADDRESS}
    )
    assert changed.status_code == 200


def pay_in_the_shop(desk: Desk) -> None:
    assert post(desk.client, order()).status_code == 201


def pay_in_the_reconciler(desk: Desk) -> None:
    desk.place()
    assert rows(desk.db, EVENTS) == []
    assert desk.run() == Counts(paid=1)


def pay_after_the_shop_died(desk: Desk) -> None:
    desk.abandon()
    assert rows(desk.db, EVENTS) == []
    assert desk.run() == Counts(paid=1)


def pay_in_the_reconciler_and_then_in_the_shop(desk: Desk) -> None:
    held = desk.hold(paystub_app)
    desk.provider.posts = [held]
    late = desk.start(lambda: post(desk.client, order()))
    assert held.arrived.wait(timeout=4), "the shop did not call PayStub"
    placed = desk.left_behind("key-1", "token-a", "payment_pending")
    set_age(desk.db, "orders", "placed_at", 120, placed)
    desk.provider.charges[placed.payment_key] = {"charge_id": "ch_1", **CHARGE}
    assert desk.run() == Counts(paid=1)
    held.released.set()
    assert late.result(timeout=5).status_code == 201


@pytest.mark.parametrize(
    "pay",
    [
        pytest.param(pay_in_the_shop, id="by the shop"),
        pytest.param(pay_in_the_reconciler, id="by the reconciler"),
        pytest.param(pay_after_the_shop_died, id="by the reconciler after the shop died"),
        pytest.param(pay_in_the_reconciler_and_then_in_the_shop, id="by both"),
    ],
)
def test_a_paid_order_writes_one_event(
    db: Database, desk: Desk, pay: Callable[[Desk], None]
) -> None:
    pay(desk)

    [(order_id, *outcome)] = rows(db, ORDERS)
    assert outcome == ["paid", "ch_1"]
    assert rows(db, EVENTS) == [unsent(order_id)]
    assert desk.run() == Counts()
    change_the_address(desk, order_id)
    assert rows(db, EVENTS) == [unsent(order_id)]


def test_an_order_that_is_not_paid_writes_no_event(
    db: Database, provider: Provider, desk: Desk
) -> None:
    desk.abandon("pending", age=0)
    desk.place("unknown", charged=False)
    desk.abandon("abandoned", charged=False)
    opened_long_ago(db, desk.place("never-charged", charged=False))
    provider.posts = [status(400)]
    assert post(desk.client, order(), b"refused").status_code == 402
    outcomes = ["pending", "unknown", "pending", "unknown", "failed"]
    assert [recorded for _, recorded, _ in rows(db, ORDERS)] == [f"payment_{o}" for o in outcomes]
    assert rows(db, OUTBOX) == []

    assert desk.run() == Counts(not_paid=1, still_unknown=2)

    outcomes = ["pending", "unknown", "unknown", "failed", "failed"]
    assert [recorded for _, recorded, _ in rows(db, ORDERS)] == [f"payment_{o}" for o in outcomes]
    assert rows(db, OUTBOX) == []


@pytest.mark.parametrize(
    ("first", "final"),
    [
        pytest.param(None, "placed", id="placed"),
        pytest.param(None, "paid", id="paid"),
        pytest.param(pay_in_the_reconciler, "paid", id="paid by the reconciler"),
    ],
)
def test_a_repeated_request_writes_no_second_event(
    dsn: str, db: Database, desk: Desk, first: Callable[[Desk], None] | None, final: str
) -> None:
    client = open_first_shop(dsn) if final == "placed" else desk.client
    if first is not None:
        first(desk)

    replies = race(dsn, db, [TestClient(client.app) for _ in range(10)], order())

    assert 201 in [reply.status_code for reply in replies]
    [(order_id, recorded, _)] = rows(db, ORDERS)
    assert recorded == final
    assert rows(db, EVENTS) == [unsent(order_id)]
    before = everything(db)
    assert [post(client, order()).status_code for _ in range(2)] == [201, 201]
    assert everything(db) == before


@pytest.mark.parametrize("broken", BREAKS_THE_ORDER)
@pytest.mark.parametrize("path", ["placed", "paid by the shop", "paid by the reconciler"])
def test_a_failure_leaves_neither_the_order_nor_its_event(
    dsn: str, db: Database, provider: Provider, desk: Desk, path: str, broken: str
) -> None:
    def look() -> list[TupleRow]:
        return rows(db, EVERYTHING_BUT_CLAIMS_AND_CHECKS) + rows(db, OUTBOX)

    def remember(method: str) -> None:
        before[:] = look()

    before: list[TupleRow] = []
    first_shop = open_first_shop(dsn)
    if path == "paid by the reconciler":
        desk.place()
    provider.during = remember
    db.execute(FAIL)
    db.execute(BREAKS_THE_ORDER[broken])

    if path == "placed":
        assert post(first_shop, order()).status_code >= 500
    elif path == "paid by the shop":
        client = desk.shop.open(raise_server_exceptions=False)
        assert post(client, order()).status_code >= 500
    else:
        with suppress(Exception):
            desk.run()

    assert rows(db, "SELECT is_called FROM failures") == [(True,)]
    assert look() == before
    assert rows(db, OUTBOX) == []

    db.execute("DROP FUNCTION fail() CASCADE")
    if path == "placed":
        assert post(first_shop, order()).status_code == 201
    else:
        placed = desk.left_behind(
            "key-1",
            "token-a",
            "payment_pending" if path == "paid by the shop" else "payment_unknown",
        )
        set_age(db, "orders", "placed_at", 120, placed)
        let_claim_lapse(db, placed)
        assert desk.run() == Counts(paid=1)
    [(order_id, *_)] = rows(db, ORDERS)
    assert rows(db, EVENTS) == [unsent(order_id)]


def test_an_event_holds_no_personal_data(dsn: str, db: Database, desk: Desk) -> None:
    assert post(open_first_shop(dsn), order(), key=b"key-9").status_code == 201
    change_the_address(desk, desk.place().order_id)
    assert desk.run() == Counts(paid=1)
    assert run_relay(dsn) == 2

    assert [payload.keys() for _, payload, _ in rows(db, EVENTS)] == [
        {"order_id", "book_id", "quantity"}
    ] * 2
    texts = [text for _, text in rows(db, OUTBOX) + rows(db, BROKER)]
    assert len(texts) == 4
    for text in texts:
        assert "client-a" not in text
        assert "MG Road" not in text


def test_the_relay_publishes_each_event_once_in_order(dsn: str, db: Database) -> None:
    first = write_event(db, details(7041))
    second = write_event(db, details(7042, "taocp-1", 2))
    third = write_event(db, {"note": ["é", None, 1.5]}, "something_else")
    db.execute("UPDATE outbox SET type = type WHERE event_id = %s", (first.event_id,))
    seen: list[tuple[Event, list[bool]]] = []
    broker = Watched(table_broker(dsn), publishing=lambda event: seen.append((event, is_sent(db))))

    assert run_relay(dsn, broker, limit=2) == 2
    assert is_sent(db) == [True, True, False]
    assert run_relay(dsn, broker) == 1
    assert is_sent(db) == [True, True, True]
    assert run_relay(dsn, broker) == 0

    assert seen == [
        (first, [False, False, False]),
        (second, [True, False, False]),
        (third, [True, True, False]),
    ]
    db.execute("UPDATE broker_messages SET type = type WHERE event_id = %s", (first.event_id,))
    messages = table_broker(dsn).receive(10)
    assert [message.event for message in messages] == [first, second, third]
    assert [(message.message_id,) for message in messages] == rows(db, MESSAGE_IDS)
    assert table_broker(dsn).receive(2) == messages[:2]


@pytest.mark.parametrize("accepted", [False, True], ids=["refused", "accepted, but no reply"])
def test_a_broker_failure_leaves_the_event_unsent(dsn: str, db: Database, accepted: bool) -> None:
    first, second, third = (write_event(db, details(order_id)) for order_id in range(3))
    tried: list[Event] = []

    def fail_at_the_second(event: Event) -> None:
        tried.append(event)
        if event == second:
            raise Outage

    broker = Watched(
        table_broker(dsn),
        publishing=ignore if accepted else fail_at_the_second,
        published=fail_at_the_second if accepted else ignore,
    )

    with pytest.raises(Outage):
        run_relay(dsn, broker)

    assert tried == [first, second]
    assert is_sent(db) == [True, False, False]
    published = [first, second] if accepted else [first]
    assert [event_id for event_id, _ in rows(db, MESSAGES)] == [e.event_id for e in published]

    assert run_relay(dsn) == 2

    assert is_sent(db) == [True, True, True]
    published += [second, third]
    assert [event_id for event_id, _ in rows(db, MESSAGES)] == [e.event_id for e in published]


def test_a_crash_between_publishing_and_marking_reserves_stock_once(dsn: str, db: Database) -> None:
    put_in_stock(db, "sicp-2e", 5)
    reply = post(open_first_shop(dsn), order(quantity=2))
    assert reply.status_code == 201
    order_id = reply.json()["order_id"]
    [(event_id, _)] = rows(db, SENT)
    before = rows(db, WAREHOUSE)

    bury(db, start_victim(dsn, db, "relay"), DIED)

    assert rows(db, EVENTS) == [unsent(order_id, quantity=2)]
    assert rows(db, MESSAGES) == [(event_id, False)]
    assert rows(db, WAREHOUSE) == before

    assert run_relay(dsn) == 1
    assert is_sent(db) == [True]
    assert rows(db, MESSAGES) == [(event_id, False)] * 2
    assert run_consumer(dsn) == 2

    assert rows(db, MESSAGES) == [(event_id, True)] * 2
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    assert rows(db, RESERVATIONS) == [(order_id, "sicp-2e", 2, "reserved")]
    assert rows(db, INBOX) == [(event_id,)]
    before = everything(db)
    assert [run_relay(dsn), run_consumer(dsn)] == [0, 0]
    assert everything(db) == before


def test_two_relays_at_once_never_publish_the_same_event(
    dsn: str, db: Database, pool: ThreadPoolExecutor
) -> None:
    events = [write_event(db, details(order_id)) for order_id in range(3)]
    arrived, released = threading.Event(), threading.Event()

    def hold(event: Event) -> None:
        arrived.set()
        released.wait(timeout=6)

    first = pool.submit(run_relay, dsn, Watched(table_broker(dsn), published=hold))
    try:
        give_up = time.monotonic() + 5
        while not arrived.wait(timeout=0.02):
            assert not first.done(), f"the first relay ended with {first.exception()!r}"
            assert time.monotonic() < give_up, "the first relay did not publish"
        assert pool.submit(run_relay, dsn).result(timeout=3) == 2
        assert pool.submit(run_relay, dsn).result(timeout=3) == 0
        assert is_sent(db) == [False, True, True]
        assert not first.done()
    finally:
        released.set()

    assert first.result(timeout=5) == 1
    assert is_sent(db) == [True, True, True]
    published = [event_id for event_id, _ in rows(db, MESSAGES)]
    assert sorted(published) == sorted(event.event_id for event in events)


def test_a_relay_that_hangs_gives_up_its_event(
    dsn: str, db: Database, pool: ThreadPoolExecutor
) -> None:
    from training.day03.outbox import relay

    put_in_stock(db, "sicp-2e", 5)
    event = write_event(db, details(7041, quantity=2))
    arrived, released = threading.Event(), threading.Event()

    def hang(event: Event) -> None:
        arrived.set()
        released.wait(timeout=20)

    stuck_broker = Watched(table_broker(dsn), published=hang)
    stuck = pool.submit(relay, dsn, stuck_broker, stuck_after_s=0.2)
    try:
        give_up = time.monotonic() + 5
        while not arrived.wait(timeout=0.02):
            assert not stuck.done(), f"the stuck relay ended with {stuck.exception()!r}"
            assert time.monotonic() < give_up, "the stuck relay did not publish"
        give_up = time.monotonic() + 3
        while (published := run_relay(dsn)) == 0:
            assert time.monotonic() < give_up, "the stuck relay kept its event"
        assert published == 1
        assert is_sent(db) == [True]
        assert rows(db, MESSAGES) == [(event.event_id, False)] * 2
        before = everything(db)
        assert not stuck.done()
    finally:
        released.set()

    assert stuck.exception(timeout=5) is not None
    assert everything(db) == before

    assert run_consumer(dsn) == 2
    assert rows(db, MESSAGES) == [(event.event_id, True)] * 2
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    assert rows(db, RESERVATIONS) == [(7041, "sicp-2e", 2, "reserved")]


def test_the_database_refuses_a_second_event_for_an_order(db: Database) -> None:
    write_event(db, details(7041))
    before = rows(db, OUTBOX)

    with pytest.raises(UniqueViolation) as refusal:
        write_event(db, details(7041, "taocp-1", 2))

    assert refusal.value.diag.constraint_name == "one_event_per_order"
    assert rows(db, OUTBOX) == before

    write_event(db, details(7041), "order_cancelled")
    write_event(db, details(7041), "order_cancelled")
    write_event(db, details(7042))
    assert [(kind, payload["order_id"]) for kind, payload, _ in rows(db, EVENTS)] == [
        ("order_placed", 7041),
        ("order_cancelled", 7041),
        ("order_cancelled", 7041),
        ("order_placed", 7042),
    ]


def test_the_consumer_reserves_stock(dsn: str, db: Database) -> None:
    put_in_stock(db, "sicp-2e", 5, reserved=1)
    put_in_stock(db, "taocp-1", 2)
    event_ids = [
        deliver(db, details(7041, "sicp-2e", 3)),
        deliver(db, details(7042, "taocp-1", 1)),
        deliver(db, details(7043, "sicp-2e", 1)),
    ]
    committed: list[bool] = []

    def look(message: Message) -> None:
        reserved = [order_id for order_id, *_ in rows(db, RESERVATIONS)]
        received = [event_id for (event_id,) in rows(db, INBOX)]
        committed.append(
            message.event.payload["order_id"] in reserved and message.event.event_id in received
        )

    assert run_consumer(dsn, Watched(table_broker(dsn), acknowledging=look)) == 3

    assert committed == [True, True, True]
    assert rows(db, STOCK) == [("sicp-2e", 5, 5), ("taocp-1", 2, 1)]
    assert rows(db, RESERVATIONS) == [
        (7041, "sicp-2e", 3, "reserved"),
        (7042, "taocp-1", 1, "reserved"),
        (7043, "sicp-2e", 1, "reserved"),
    ]
    assert rows(db, INBOX) == [(event_id,) for event_id in sorted(event_ids)]
    assert is_acknowledged(db) == [True, True, True]
    before = everything(db)
    assert run_consumer(dsn) == 0
    assert everything(db) == before


@pytest.mark.parametrize("dies", ["during the work", "after the commit"])
def test_a_consumer_that_dies_before_acknowledging_reserves_once(
    dsn: str, db: Database, dies: str
) -> None:
    put_in_stock(db, "sicp-2e", 5)
    event_id = deliver(db, details(7041, "sicp-2e", 2))

    if dies == "after the commit":
        bury(db, start_victim(dsn, db, "consume"), DIED)
        assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    else:
        with holding_the_first(dsn, db, "at the stock") as gate:
            process = start_victim(dsn, db, "consume")
            try:
                wait_for_locks(db, 1, lambda: process.poll() is not None)
            finally:
                process.kill()
                process.wait(timeout=5)
            gate.rollback()
        bury(db, process, -signal.SIGKILL)
    assert rows(db, MESSAGES) == [(event_id, False)]
    assert len(rows(db, INBOX)) == len(rows(db, RESERVATIONS))

    assert run_consumer(dsn) == 1

    assert rows(db, MESSAGES) == [(event_id, True)]
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    assert rows(db, RESERVATIONS) == [(7041, "sicp-2e", 2, "reserved")]
    assert rows(db, INBOX) == [(event_id,)]


@pytest.mark.parametrize(
    ("consumers", "copies"),
    [
        pytest.param(2, 1, id="two"),
        pytest.param(8, 2, id="eight, and published twice"),
    ],
)
def test_two_consumers_at_once_reserve_once(
    dsn: str, db: Database, pool: ThreadPoolExecutor, consumers: int, copies: int
) -> None:
    put_in_stock(db, "sicp-2e", 5)
    event_id = deliver(db, details(7041, "sicp-2e", 2))
    for _ in range(copies - 1):
        deliver(db, details(7041, "sicp-2e", 2), event_id=event_id)

    with holding_the_first(dsn, db, "at the stock") as gate:
        runs = [pool.submit(run_consumer, dsn) for _ in range(consumers)]
        wait_for_locks(db, consumers, any_done(runs))
        assert is_acknowledged(db) == [False] * copies
        gate.rollback()

    assert [run.result(timeout=5) for run in runs] == [copies] * consumers
    assert is_acknowledged(db) == [True] * copies
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    assert rows(db, RESERVATIONS) == [(7041, "sicp-2e", 2, "reserved")]
    assert rows(db, INBOX) == [(event_id,)]


@pytest.mark.parametrize("broken", BREAKS_THE_RESERVATION)
def test_a_failure_while_reserving_leaves_no_inbox_row(dsn: str, db: Database, broken: str) -> None:
    put_in_stock(db, "sicp-2e", 5)
    event_id = deliver(db, details(7041, "sicp-2e", 2))
    before = everything(db)
    db.execute(FAIL)
    db.execute(BREAKS_THE_RESERVATION[broken])

    assert run_consumer(dsn) == 0

    assert rows(db, "SELECT is_called FROM failures") == [(True,)]
    assert rows(db, INBOX) == []
    assert everything(db) == before

    db.execute("DROP FUNCTION fail() CASCADE")
    assert run_consumer(dsn) == 1
    assert rows(db, MESSAGES) == [(event_id, True)]
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
    assert rows(db, RESERVATIONS) == [(7041, "sicp-2e", 2, "reserved")]


def test_a_message_that_fails_does_not_block_the_others(
    dsn: str, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    put_in_stock(db, "sicp-2e", 5)
    put_in_stock(db, "forbidden-book", 5)
    orders = {
        880_417_001: "forbidden-book",
        880_417_002: "sicp-2e",
        880_417_003: "forbidden-book",
        880_417_004: "sicp-2e",
    }
    for order_id, book_id in orders.items():
        deliver(db, details(order_id, book_id, 2))
    db.execute(
        "ALTER TABLE stock_reservations ADD CONSTRAINT refuses CHECK (book_id <> 'forbidden-book')"
    )
    caplog.clear()

    assert run_consumer(dsn) == 2

    assert is_acknowledged(db) == [False, True, False, True]
    assert rows(db, STOCK) == [("forbidden-book", 5, 0), ("sicp-2e", 5, 4)]
    assert rows(db, RESERVATIONS) == [
        (880_417_002, "sicp-2e", 2, "reserved"),
        (880_417_004, "sicp-2e", 2, "reserved"),
    ]
    assert len(rows(db, INBOX)) == 2
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) >= 2
    for record in caplog.records:
        text = logging.Formatter().format(record)
        assert "forbidden-book" not in text
        assert "880417" not in text

    db.execute("ALTER TABLE stock_reservations DROP CONSTRAINT refuses")
    assert run_consumer(dsn) == 2
    assert is_acknowledged(db) == [True] * 4
    assert rows(db, STOCK) == [("forbidden-book", 5, 4), ("sicp-2e", 5, 4)]


def test_an_order_without_enough_stock_is_short(dsn: str, db: Database) -> None:
    put_in_stock(db, "too-few", 2)
    put_in_stock(db, "too-few-left", 5, reserved=4)
    put_in_stock(db, "all-reserved", 2, reserved=2)
    put_in_stock(db, "none-on-hand", 0)
    before = rows(db, STOCK)
    orders = [
        details(7041, "too-few", 3),
        details(7042, "too-few-left", 2),
        details(7043, "all-reserved", 1),
        details(7044, "none-on-hand", 1),
        details(7045, "no-stock-row", 1),
    ]
    event_ids = [deliver(db, payload) for payload in orders]

    assert run_consumer(dsn) == 5

    assert rows(db, STOCK) == before
    short = [(*payload.values(), "short") for payload in orders]
    assert rows(db, RESERVATIONS) == short
    assert rows(db, INBOX) == [(event_id,) for event_id in sorted(event_ids)]
    assert is_acknowledged(db) == [True] * 5

    db.execute("UPDATE stock SET on_hand = 9")
    put_in_stock(db, "no-stock-row", 9)
    for event_id, payload in zip(event_ids, orders, strict=True):
        deliver(db, payload, event_id=event_id)
    deliver(db, details(7046, "too-few", 9))
    restocked = rows(db, STOCK)
    assert run_consumer(dsn) == 6
    assert rows(db, RESERVATIONS) == [*short, (7046, "too-few", 9, "reserved")]
    assert [row for row in rows(db, STOCK) if row not in restocked] == [("too-few", 9, 9)]


def test_two_orders_for_the_last_copy_reserve_it_once(
    dsn: str, db: Database, pool: ThreadPoolExecutor
) -> None:
    put_in_stock(db, "sicp-2e", 3, reserved=2)
    for order_id in [7041, 7042]:
        deliver(db, details(order_id))
    shares = [{message_id} for (message_id,) in rows(db, MESSAGE_IDS)]

    with holding_the_first(dsn, db, "at the stock") as gate:
        runs: list[Future[int]] = []
        for number, share in enumerate(shares, start=1):
            broker = Watched(table_broker(dsn), shows=share)
            runs.append(pool.submit(run_consumer, dsn, broker))
            wait_for_locks(db, number, any_done(runs))
        gate.rollback()

    assert [run.result(timeout=5) for run in runs] == [1, 1]
    assert is_acknowledged(db) == [True, True]
    assert rows(db, STOCK) == [("sicp-2e", 3, 3)]
    assert sorted(outcome for *_, outcome in rows(db, RESERVATIONS)) == ["reserved", "short"]
    assert len(rows(db, INBOX)) == 2


def test_another_type_of_event_is_ignored(dsn: str, db: Database) -> None:
    put_in_stock(db, "sicp-2e", 5)
    event_ids = [
        deliver(db, details(7041, "sicp-2e", 2), "order_cancelled"),
        deliver(db, {"note": "nothing like an order"}, "something_else"),
    ]
    before = rows(db, STOCK)

    assert run_consumer(dsn) == 2

    assert rows(db, STOCK) == before
    assert rows(db, RESERVATIONS) == []
    assert rows(db, INBOX) == [(event_id,) for event_id in sorted(event_ids)]
    assert is_acknowledged(db) == [True, True]

    deliver(db, details(7041, "sicp-2e", 2))
    assert run_consumer(dsn) == 1
    assert rows(db, STOCK) == [("sicp-2e", 5, 2)]
