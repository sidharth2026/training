"""A3.7: old keys are deleted, except those whose loss could cost money."""

from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import timedelta
from typing import LiteralString, TypedDict, Unpack

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.rows import TupleRow
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    ANSWER_CODES,
    ANSWERS,
    EVERYTHING,
    ORDERS,
    Database,
    Provider,
    assert_refused,
    order,
    post,
    rows,
    serving,
    status,
)
from tests.day03.test_outbox import (
    any_done,
    deliver,
    details,
    open_first_shop,
    put_in_stock,
    wait_for_locks,
)
from tests.day03.test_reconciler import (
    THE_FIRST_WAITS,
    Counts,
    Desk,
    assert_outcome,
    opened_long_ago,
)

WAIT = 5
WEEK = timedelta(days=7)
MONTH = timedelta(days=30)

OUTCOMES = [
    pytest.param([], 201, id="paid"),
    pytest.param([status(400)], 402, id="not paid"),
    pytest.param([status(504)] * 3, 202, id="unknown"),
]
BOOKS: LiteralString = """
    SELECT order_id, client_id, book_id, quantity FROM orders ORDER BY order_id
"""
KEYS: LiteralString = """
    SELECT key FROM idempotency_keys ORDER BY key
"""
KEYS_IN_FULL: LiteralString = """
    SELECT key, k::text FROM idempotency_keys k ORDER BY key
"""
OTHER_TABLES: LiteralString = """
    SELECT tablename FROM pg_tables
    WHERE schemaname = current_schema() AND tablename <> 'idempotency_keys'
"""
DELETED: LiteralString = """
    SELECT key FROM deletions ORDER BY key
"""
DELETED_AT_ONCE: LiteralString = """
    SELECT count(*) FROM deletions GROUP BY transaction
"""
LOG_DELETIONS: LiteralString = """
    CREATE TABLE deletions (transaction xid8, key text);
    CREATE FUNCTION log_deletion() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO deletions VALUES (pg_current_xact_id(), OLD.key);
        RETURN NULL;
    END $$;
    CREATE TRIGGER logs AFTER DELETE ON idempotency_keys
        FOR EACH ROW EXECUTE FUNCTION log_deletion()
"""
FAIL_FROM_THE_FIFTH: LiteralString = """
    CREATE SEQUENCE attempts;
    CREATE FUNCTION fail_from_the_fifth() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF nextval('attempts') >= 5 THEN
            RAISE EXCEPTION 'broken on purpose';
        END IF;
        RETURN OLD;
    END $$;
    CREATE TRIGGER broken BEFORE DELETE ON idempotency_keys
        FOR EACH ROW EXECUTE FUNCTION fail_from_the_fifth()
"""
ONE_KEY_COMES_OF_AGE_AT_EACH_DELETION: LiteralString = """
    CREATE TABLE age (older_than interval);
    CREATE FUNCTION come_of_age() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE idempotency_keys SET created_at = clock_timestamp() - older_than
        FROM age WHERE key = 'ageing';
        RETURN NULL;
    END $$;
    CREATE TRIGGER ages AFTER DELETE ON idempotency_keys
        FOR EACH STATEMENT EXECUTE FUNCTION come_of_age()
"""
WAITS: dict[str, LiteralString] = {
    "after deleting": "CREATE TRIGGER waits AFTER DELETE ON idempotency_keys"
    " FOR EACH STATEMENT EXECUTE FUNCTION wait_if_first()",
    "at the commit": "CREATE CONSTRAINT TRIGGER waits AFTER DELETE ON idempotency_keys"
    " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION wait_if_first()",
    "after claiming": "CREATE FUNCTION wait() RETURNS trigger LANGUAGE plpgsql"
    " AS $$ BEGIN LOCK TABLE gate IN SHARE MODE; RETURN NULL; END $$;"
    " CREATE TRIGGER waits AFTER INSERT ON idempotency_keys"
    " FOR EACH STATEMENT EXECUTE FUNCTION wait()",
}


class Settings(TypedDict, total=False):
    batch: int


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
def pool() -> Iterator[ThreadPoolExecutor]:
    pool = ThreadPoolExecutor(max_workers=25)
    try:
        yield pool
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def start(
    pool: ThreadPoolExecutor, dsn: str, older_than: timedelta = WEEK, **settings: Unpack[Settings]
) -> Future[int]:
    from training.day03.expiry import expire_keys

    return pool.submit(expire_keys, dsn, older_than=older_than, **settings)


def expire(
    pool: ThreadPoolExecutor, dsn: str, older_than: timedelta = WEEK, **settings: Unpack[Settings]
) -> int:
    return start(pool, dsn, older_than, **settings).result(timeout=WAIT)


def place(client: TestClient, *keys: str) -> list[httpx.Response]:
    replies = [post(client, order(), key.encode()) for key in keys]
    assert [reply.status_code for reply in replies] == [201] * len(keys)
    return replies


def set_key_age(db: Database, age: timedelta, *keys: str) -> None:
    changed = db.execute(
        "UPDATE idempotency_keys SET created_at = now() - make_interval(secs => %s)"
        " WHERE key = ANY(%s)",
        (age.total_seconds(), list(keys)),
    )
    assert changed.rowcount == len(keys)


def keys_left(db: Database) -> list[str]:
    return [key for (key,) in rows(db, KEYS)]


def other_tables(db: Database) -> dict[str, list[TupleRow]]:
    return {
        name: db.execute(
            sql.SQL("SELECT t::text FROM {} t ORDER BY 1").format(sql.Identifier(name))
        ).fetchall()
        for (name,) in rows(db, OTHER_TABLES)
    }


@contextmanager
def holding(dsn: str, db: Database, place: str) -> Iterator[Database]:
    db.execute(THE_FIRST_WAITS)
    db.execute(WAITS[place])
    with psycopg.connect(dsn) as gate:
        gate.execute("LOCK TABLE gate IN EXCLUSIVE MODE")
        yield gate


@pytest.mark.parametrize(
    ("book_id", "quantity"),
    [pytest.param("sicp-2e", 1, id="same body"), pytest.param("taocp-1", 2, id="another body")],
)
def test_a_request_repeated_after_its_key_expires_is_treated_as_new(
    dsn: str, db: Database, pool: ThreadPoolExecutor, book_id: str, quantity: int
) -> None:
    client = open_first_shop(dsn)
    [first] = place(client, "key-1")
    set_key_age(db, MONTH, "key-1")

    assert expire(pool, dsn) == 1

    assert keys_left(db) == []
    content = order(book_id, quantity)
    second = pool.submit(post, client, content).result(timeout=WAIT)
    assert second.status_code == 201
    assert second.json()["status"] == "placed"
    assert rows(db, BOOKS) == [
        (first.json()["order_id"], "client-a", "sicp-2e", 1),
        (second.json()["order_id"], "client-a", book_id, quantity),
    ]
    assert rows(db, ANSWERS) == [("client-a", "key-1", 201, second.json())]
    assert post(client, content).content == second.content
    assert len(rows(db, ORDERS)) == 2


def test_a_request_repeated_before_that_gets_the_stored_answer(
    dsn: str, db: Database, pool: ThreadPoolExecutor
) -> None:
    client = open_first_shop(dsn)
    first, _ = place(client, "key-1", "expired")
    set_key_age(db, WEEK - timedelta(hours=2), "key-1")
    set_key_age(db, MONTH, "expired")

    assert expire(pool, dsn) == 1

    before = rows(db, EVERYTHING)
    repeat = post(client, order())
    assert repeat.status_code == 201
    assert repeat.content == first.content
    assert_refused(post(client, order(quantity=2)), 422, "IDEMPOTENCY_KEY_REUSED")
    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize(
    "older_than",
    [
        pytest.param(timedelta(seconds=90), id="seconds"),
        pytest.param(timedelta(days=7), id="days"),
    ],
)
def test_only_keys_older_than_the_age_are_deleted(
    dsn: str, db: Database, pool: ThreadPoolExecutor, older_than: timedelta
) -> None:
    ages = {"ageing": 0.5, "much-older": 3, "new": 0, "older": 1.1, "younger": 0.9}
    place(open_first_shop(dsn), *ages)
    for key, share in ages.items():
        set_key_age(db, older_than * share, key)
    db.execute(ONE_KEY_COMES_OF_AGE_AT_EACH_DELETION)
    db.execute("INSERT INTO age VALUES (make_interval(secs => %s))", (older_than.total_seconds(),))

    assert expire(pool, dsn, older_than, batch=1) == 2

    assert keys_left(db) == ["ageing", "new", "younger"]


def test_a_key_without_an_answer_is_never_deleted(
    dsn: str, db: Database, desk: Desk, pool: ThreadPoolExecutor
) -> None:
    place(open_first_shop(dsn), "answered")
    desk.abandon("abandoned")
    db.execute(
        "INSERT INTO idempotency_keys (client_id, key, request_hash)"
        " VALUES ('client-a', 'without-an-order', 'hash')"
    )
    set_key_age(db, MONTH, "answered", "abandoned", "without-an-order")
    before = rows(db, KEYS_IN_FULL)

    assert expire(pool, dsn) == 1

    assert rows(db, KEYS_IN_FULL) == [row for row in before if row[0] != "answered"]
    assert keys_left(db) == ["abandoned", "without-an-order"]
    assert_refused(post(desk.client, order(), b"abandoned"), 409, "REQUEST_IN_PROGRESS")


@pytest.mark.parametrize(("posts", "code"), OUTCOMES)
def test_the_key_of_a_payment_is_kept_while_its_order_exists(
    dsn: str,
    db: Database,
    provider: Provider,
    desk: Desk,
    pool: ThreadPoolExecutor,
    posts: list[ASGIApp],
    code: int,
) -> None:
    place(open_first_shop(dsn), "without-a-payment")
    provider.posts = list(posts)
    first = post(desk.client, order())
    assert first.status_code == code
    set_key_age(db, MONTH, "without-a-payment", "key-1")
    before = rows(db, KEYS_IN_FULL)
    calls = list(provider.calls)

    assert expire(pool, dsn) == 1

    assert keys_left(db) == ["key-1"]
    assert rows(db, KEYS_IN_FULL) == [row for row in before if row[0] == "key-1"]
    repeat = post(desk.client, order())
    assert repeat.status_code == code
    assert repeat.content == first.content
    assert provider.calls == calls


def test_a_key_is_kept_when_the_record_of_its_order_is_gone(
    dsn: str, db: Database, provider: Provider, desk: Desk, pool: ThreadPoolExecutor
) -> None:
    [paid] = place(desk.client, "paid")
    place(open_first_shop(dsn), "placed")
    set_key_age(db, MONTH, "paid", "placed")
    assert db.execute("DELETE FROM orders").rowcount == 2
    keys = rows(db, KEYS_IN_FULL)
    before = other_tables(db)
    assert before["orders"] == []
    assert len(before["outbox"]) == 2
    calls = list(provider.calls)
    charges = deepcopy(provider.charges)
    assert len(charges) == 1

    assert expire(pool, dsn) == 0

    assert keys_left(db) == ["paid", "placed"]
    repeat = pool.submit(post, desk.client, order(), b"paid").result(timeout=WAIT)
    assert repeat.status_code == 201
    assert repeat.content == paid.content
    assert rows(db, KEYS_IN_FULL) == keys
    assert other_tables(db) == before
    assert provider.calls == calls
    assert provider.charges == charges


@pytest.mark.parametrize(
    ("charged", "settled", "outcome", "charge_ids"),
    [
        pytest.param(True, Counts(paid=2), "paid", ["ch_1", "ch_2"], id="charged"),
        pytest.param(
            False, Counts(paid=1, not_paid=1), "payment_failed", [None, "ch_1"], id="never charged"
        ),
    ],
)
def test_an_unknown_payment_can_still_be_settled_after_a_run(
    dsn: str,
    db: Database,
    desk: Desk,
    pool: ThreadPoolExecutor,
    charged: bool,
    settled: Counts,
    outcome: str,
    charge_ids: list[str | None],
) -> None:
    unknown = desk.place("unknown", charged=charged)
    abandoned = desk.abandon("abandoned")
    opened_long_ago(db, unknown)
    set_key_age(db, MONTH, "unknown", "abandoned")

    assert expire(pool, dsn) == 0
    assert desk.run() == settled
    assert expire(pool, dsn) == 0

    assert_outcome(db, unknown, outcome, charge_ids[0])
    assert_outcome(db, abandoned, "paid", charge_ids[1])
    repeat = post(desk.client, order(), b"unknown")
    assert repeat.status_code == ANSWER_CODES[outcome]
    assert repeat.json() == {"order_id": unknown.order_id, "status": outcome}


@pytest.mark.parametrize(("posts", "code"), OUTCOMES)
def test_a_payment_whose_key_was_deleted_by_hand_is_not_made_twice(
    db: Database,
    provider: Provider,
    desk: Desk,
    pool: ThreadPoolExecutor,
    posts: list[ASGIApp],
    code: int,
) -> None:
    client = desk.shop.open(raise_server_exceptions=False)
    provider.posts = list(posts)
    assert post(client, order()).status_code == code
    assert db.execute("DELETE FROM idempotency_keys").rowcount == 1
    orders = rows(db, ORDERS)
    charges = deepcopy(provider.charges)

    pool.submit(post, client, order()).result(timeout=WAIT)

    assert len(orders) == 1
    assert rows(db, ORDERS) == orders
    assert provider.charges == charges


def test_a_run_changes_nothing_but_the_keys(
    dsn: str, db: Database, provider: Provider, desk: Desk, pool: ThreadPoolExecutor
) -> None:
    [first, _] = place(open_first_shop(dsn), "placed-1", "placed-2")
    place(desk.client, "paid")
    provider.posts = [status(400)]
    assert post(desk.client, order(), b"not-paid").status_code == 402
    desk.place("unknown")
    desk.abandon("abandoned")
    order_id = first.json()["order_id"]
    put_in_stock(db, "sicp-2e", 5, reserved=1)
    event_id = deliver(db, details(order_id))
    db.execute("INSERT INTO inbox (event_id) VALUES (%s)", (event_id,))
    db.execute(
        "INSERT INTO stock_reservations (order_id, book_id, quantity, status)"
        " VALUES (%s, 'sicp-2e', 1, 'reserved')",
        (order_id,),
    )
    set_key_age(db, MONTH, *keys_left(db))
    keys = rows(db, KEYS_IN_FULL)
    before = other_tables(db)
    assert {name for name, content in before.items() if content} >= {
        "orders",
        "payment_reconciliations",
        "outbox",
        "broker_messages",
        "inbox",
        "stock",
        "stock_reservations",
    }

    assert expire(pool, dsn) == 2

    assert other_tables(db) == before
    assert rows(db, KEYS_IN_FULL) == [row for row in keys if not row[0].startswith("placed")]
    assert keys_left(db) == ["abandoned", "not-paid", "paid", "unknown"]


@pytest.mark.parametrize("batch", [1, 3])
def test_keys_are_deleted_in_batches(
    dsn: str, db: Database, pool: ThreadPoolExecutor, batch: int
) -> None:
    keys = [f"key-{n}" for n in range(8)]
    place(open_first_shop(dsn), *keys)
    set_key_age(db, MONTH, *keys)
    db.execute(LOG_DELETIONS)
    db.execute(FAIL_FROM_THE_FIFTH)

    cut_short = start(pool, dsn, batch=batch)
    wait([cut_short], timeout=WAIT)

    assert cut_short.done(), "the run did not stop at the error"
    kept = keys_left(db)
    finished = [key for (key,) in rows(db, DELETED)]
    assert sorted(kept + finished) == keys
    assert 4 - batch < len(finished) <= 4

    db.execute("DROP FUNCTION fail_from_the_fifth() CASCADE")
    assert expire(pool, dsn, batch=batch) == len(kept)

    assert keys_left(db) == []
    assert [key for (key,) in rows(db, DELETED)] == keys
    assert max(count for (count,) in rows(db, DELETED_AT_ONCE)) <= batch


@pytest.mark.parametrize(
    "lock",
    [
        pytest.param("SELECT FROM idempotency_keys WHERE key = 'key-0' FOR UPDATE", id="update"),
        pytest.param(
            "SELECT FROM idempotency_keys WHERE key = 'key-0' FOR KEY SHARE", id="key share"
        ),
    ],
)
def test_a_locked_key_is_left_for_the_next_run(
    dsn: str, db: Database, pool: ThreadPoolExecutor, lock: LiteralString
) -> None:
    keys = ["key-0", "key-1", "key-2"]
    place(open_first_shop(dsn), *keys)
    for number, key in enumerate(keys):
        set_key_age(db, MONTH - timedelta(days=number), key)

    with psycopg.connect(dsn) as somebody_else:
        assert somebody_else.execute(lock).rowcount == 1
        assert expire(pool, dsn, batch=1) == 2
        assert keys_left(db) == ["key-0"]
        assert expire(pool, dsn, batch=1) == 0
        assert keys_left(db) == ["key-0"]

    assert expire(pool, dsn, batch=1) == 1
    assert keys_left(db) == []


@pytest.mark.parametrize("held", ["after deleting", "at the commit"])
def test_two_runs_at_once_delete_each_key_once(
    dsn: str, db: Database, pool: ThreadPoolExecutor, held: str
) -> None:
    keys = [f"key-{n}" for n in range(5)]
    place(open_first_shop(dsn), *keys)
    set_key_age(db, MONTH, *keys)
    db.execute(LOG_DELETIONS)

    with holding(dsn, db, held) as gate:
        first = start(pool, dsn, batch=2)
        wait_for_locks(db, 1, first.done)
        second = expire(pool, dsn, batch=2)
        assert 3 <= second == len(rows(db, DELETED))
        assert not first.done()
        gate.rollback()

    assert first.result(timeout=WAIT) + second == 5
    assert keys_left(db) == []
    assert [key for (key,) in rows(db, DELETED)] == keys


def test_a_repeat_while_its_key_is_being_deleted_is_treated_as_new(
    dsn: str, db: Database, pool: ThreadPoolExecutor
) -> None:
    client = open_first_shop(dsn)
    [first] = place(client, "key-1")
    set_key_age(db, MONTH, "key-1")

    with holding(dsn, db, "after deleting") as gate:
        run = start(pool, dsn)
        wait_for_locks(db, 1, run.done)
        repeats = [pool.submit(post, TestClient(client.app), order()) for _ in range(20)]
        wait_for_locks(db, 21, any_done(repeats))
        gate.rollback()

    assert run.result(timeout=WAIT) == 1
    replies = [repeat.result(timeout=WAIT) for repeat in repeats]
    assert {reply.status_code for reply in replies} == {201}
    assert len({reply.content for reply in replies}) == 1
    order_ids = [first.json()["order_id"], replies[0].json()["order_id"]]
    assert rows(db, ORDERS) == [(order_id, "placed", None) for order_id in order_ids]
    assert rows(db, ANSWERS) == [("client-a", "key-1", 201, replies[0].json())]


@pytest.mark.parametrize(
    ("shop", "repeats", "outcome", "charge_id"),
    [
        pytest.param("orders", 5, "placed", None, id="orders"),
        pytest.param("checkout", 1, "paid", "ch_1", id="checkout"),
    ],
)
def test_a_key_deleted_between_claiming_and_reading_is_claimed_again(
    dsn: str,
    db: Database,
    desk: Desk,
    pool: ThreadPoolExecutor,
    shop: str,
    repeats: int,
    outcome: str,
    charge_id: str | None,
) -> None:
    client = open_first_shop(dsn)
    [first] = place(client, "key-1")
    if shop == "checkout":
        client = desk.shop.open(raise_server_exceptions=False)

    with holding(dsn, db, "after claiming") as gate:
        held = [
            pool.submit(post, TestClient(client.app, raise_server_exceptions=False), order())
            for _ in range(repeats)
        ]
        wait_for_locks(db, repeats, any_done(held))
        assert db.execute("DELETE FROM idempotency_keys").rowcount == 1
        gate.rollback()

    replies = [reply.result(timeout=WAIT) for reply in held]
    assert [reply.status_code for reply in replies] == [201] * repeats
    assert len({reply.content for reply in replies}) == 1
    answer = replies[0].json()
    assert rows(db, ORDERS) == [
        (first.json()["order_id"], "placed", None),
        (answer["order_id"], outcome, charge_id),
    ]
    assert rows(db, ANSWERS) == [("client-a", "key-1", 201, answer)]
    assert post(client, order()).content == replies[0].content


@pytest.mark.parametrize(
    ("older_than", "batch"),
    [
        pytest.param(timedelta(0), 1000, id="no age"),
        pytest.param(timedelta(microseconds=-1), 1000, id="just below zero"),
        pytest.param(WEEK, 0, id="empty batch"),
        pytest.param(WEEK, -1, id="negative batch"),
    ],
)
def test_an_invalid_age_or_batch_is_refused(
    dsn: str, db: Database, pool: ThreadPoolExecutor, older_than: timedelta, batch: int
) -> None:
    place(open_first_shop(dsn), "key-1", "key-2")
    set_key_age(db, MONTH, "key-1", "key-2")

    with pytest.raises(ValueError):
        expire(pool, dsn, older_than, batch=batch)

    assert keys_left(db) == ["key-1", "key-2"]
    assert expire(pool, dsn, timedelta(microseconds=1), batch=1) == 2
