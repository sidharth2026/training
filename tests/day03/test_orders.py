"""A3.2: POST /orders places an order once however many times the request arrives."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import LiteralString

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from psycopg.rows import TupleRow

CLIENTS = {"token-a": "client-a", "token-b": "client-b"}
VISIBLE_ASCII = bytes(range(0x21, 0x7F))

ORDERS: LiteralString = """
    SELECT order_id, client_id, book_id, quantity FROM orders ORDER BY order_id
"""
ANSWERS: LiteralString = """
    SELECT client_id, key, response_code, response_body
    FROM idempotency_keys ORDER BY client_id, key
"""
EVERYTHING: LiteralString = """
    SELECT 'order', o::text FROM orders o
    UNION ALL
    SELECT 'key', k::text FROM idempotency_keys k
    ORDER BY 1, 2
"""
BLOCKED: LiteralString = """
    SELECT count(*) FROM pg_stat_activity
    WHERE application_name = current_setting('application_name') AND wait_event_type = 'Lock'
"""


def app(dsn: str) -> FastAPI:
    from training.day03.orders import create_app

    return create_app(dsn, CLIENTS)


def rows(dsn: str, query: LiteralString) -> list[TupleRow]:
    with psycopg.connect(dsn) as conn:
        return conn.execute(query).fetchall()


def order(book_id: object = "sicp-2e", quantity: object = 1, **others: object) -> bytes:
    return json.dumps({"book_id": book_id, "quantity": quantity, **others}).encode()


def post(
    client: TestClient,
    content: bytes,
    key: bytes | None = b"key-1",
    authorization: bytes | None = b"Bearer token-a",
) -> Response:
    headers = [(b"Content-Type", b"application/json")]
    if key is not None:
        headers.append((b"Idempotency-Key", key))
    if authorization is not None:
        headers.append((b"Authorization", authorization))
    reply: Response = client.post("/orders", content=content, headers=headers)
    return reply


def race(dsn: str, contents: list[bytes]) -> list[Response]:
    apps = [app(dsn), app(dsn)]
    start = threading.Barrier(len(contents), timeout=10)

    def send(n: int) -> Response:
        client = TestClient(apps[n % len(apps)])
        start.wait()
        return post(client, contents[n])

    pool = ThreadPoolExecutor(max_workers=len(contents))
    try:
        with (
            psycopg.connect(dsn, autocommit=True) as watcher,
            psycopg.connect(dsn) as gate,
        ):
            gate.execute("LOCK TABLE orders, idempotency_keys IN SHARE ROW EXCLUSIVE MODE")
            replies = [pool.submit(send, n) for n in range(len(contents))]
            give_up = time.monotonic() + 5
            while time.monotonic() < give_up and not any(reply.done() for reply in replies):
                if watcher.execute(BLOCKED).fetchone() == (len(contents),):
                    break
        return [reply.result(timeout=20) for reply in replies]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def assert_refused(reply: Response, status: int, code: str) -> None:
    assert reply.status_code == status
    refusal = reply.json()
    assert refusal.keys() == {"code", "detail"}
    assert refusal["code"] == code
    assert isinstance(refusal["detail"], str)


def assert_invalid_order(reply: Response) -> None:
    assert reply.status_code == 422
    assert "code" not in reply.json()
    assert isinstance(reply.json()["detail"], list)


@pytest.mark.parametrize(
    ("key", "book_id", "quantity"),
    [
        pytest.param(b"key-1", "sicp-2e", 1, id="ordinary"),
        pytest.param(b"!", "7", 1, id="shortest"),
        pytest.param((VISIBLE_ASCII * 3)[:200], "Aa0-" * 16, 1000, id="longest"),
    ],
)
def test_a_new_order_is_placed_and_answered_201(
    dsn: str, key: bytes, book_id: str, quantity: int
) -> None:
    reply = post(TestClient(app(dsn)), order(book_id, quantity), key=key)

    assert reply.status_code == 201
    [(order_id, *placed)] = rows(dsn, ORDERS)
    assert placed == ["client-a", book_id, quantity]
    assert reply.json() == {"order_id": order_id, "status": "placed"}
    assert rows(dsn, ANSWERS) == [("client-a", key.decode(), 201, reply.json())]


def test_a_missing_key_is_400(dsn: str) -> None:
    reply = post(TestClient(app(dsn)), order(), key=None)

    assert_refused(reply, 400, "IDEMPOTENCY_KEY_MISSING")
    assert rows(dsn, EVERYTHING) == []


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(b"", id="empty"),
        pytest.param(b"k" * 201, id="too long"),
        pytest.param(b"two words", id="space"),
        pytest.param(b"two\twords", id="tab"),
        pytest.param(b"key\x7f", id="delete character"),
        pytest.param("clé".encode("latin-1"), id="accent"),
    ],
)
def test_a_malformed_key_is_400(dsn: str, key: bytes) -> None:
    reply = post(TestClient(app(dsn)), order(), key=key)

    assert_refused(reply, 400, "IDEMPOTENCY_KEY_INVALID")
    assert rows(dsn, EVERYTHING) == []


def test_fifty_identical_requests_at_once_place_one_order(dsn: str) -> None:
    replies = race(dsn, [order()] * 50)

    assert [reply.status_code for reply in replies] == [201] * 50
    assert len({reply.content for reply in replies}) == 1
    answer = replies[0].json()
    assert rows(dsn, ORDERS) == [(answer["order_id"], "client-a", "sicp-2e", 1)]
    assert rows(dsn, ANSWERS) == [("client-a", "key-1", 201, answer)]


def test_a_repeat_gets_the_same_bytes_as_the_first_answer(dsn: str) -> None:
    client = TestClient(app(dsn))
    restarted = TestClient(app(dsn))
    first = post(client, order())
    assert first.status_code == 201

    for repeat in [post(client, order()), post(client, order()), post(restarted, order())]:
        assert repeat.status_code == 201
        assert repeat.content == first.content
    assert len(rows(dsn, ORDERS)) == 1


def test_a_replay_returns_the_stored_body_not_a_new_one(dsn: str) -> None:
    client = TestClient(app(dsn))
    first = post(client, order())
    assert first.status_code == 201
    other_id = first.json()["order_id"] + 1000
    with psycopg.connect(dsn) as conn:
        conn.execute(
            "UPDATE idempotency_keys"
            " SET response_body = jsonb_set(response_body, '{order_id}', to_jsonb(%s::bigint))",
            (other_id,),
        )

    replay = post(client, order())

    assert replay.status_code == 201
    assert replay.json() == {"order_id": other_id, "status": "placed"}


@pytest.mark.parametrize(
    "layout",
    [
        pytest.param(b'{"quantity": 1, "book_id": "sicp-2e"}', id="order of the fields"),
        pytest.param(b' {"book_id":"sicp-2e",\r\n\t"quantity" : 1}\n', id="whitespace"),
        pytest.param(b'{"book_id": "\\u0073icp-2e", "quantity": 1}', id="escaped letter"),
    ],
)
def test_the_same_order_in_another_layout_is_a_repeat(dsn: str, layout: bytes) -> None:
    client = TestClient(app(dsn))
    first = post(client, b'{"book_id": "sicp-2e", "quantity": 1}')
    assert first.status_code == 201

    repeat = post(client, layout)

    assert repeat.status_code == 201
    assert repeat.content == first.content
    assert len(rows(dsn, ORDERS)) == 1


@pytest.mark.parametrize(
    ("placed", "different"),
    [
        pytest.param(order("sicp-2e", 1), order("sicp-2e", 2), id="quantity"),
        pytest.param(order("sicp-2e", 1), order("taocp-1", 1), id="book"),
        pytest.param(order("sicp-2e", 1), order("SICP-2e", 1), id="capitals"),
        pytest.param(order("sicp-2", 11), order("sicp-21", 1), id="same characters in a row"),
    ],
)
def test_the_same_key_with_a_different_order_is_422(
    dsn: str, placed: bytes, different: bytes
) -> None:
    client = TestClient(app(dsn))
    first = post(client, placed)
    assert first.status_code == 201
    before = rows(dsn, EVERYTHING)

    assert_refused(post(client, different), 422, "IDEMPOTENCY_KEY_REUSED")

    assert rows(dsn, EVERYTHING) == before
    repeat = post(client, placed)
    assert repeat.status_code == 201
    assert repeat.content == first.content


def test_different_orders_racing_for_one_key_place_one_order(dsn: str) -> None:
    replies = race(dsn, [order(quantity=n + 1) for n in range(20)])

    [winner] = [n for n, reply in enumerate(replies) if reply.status_code == 201]
    for loser in replies[:winner] + replies[winner + 1 :]:
        assert_refused(loser, 422, "IDEMPOTENCY_KEY_REUSED")
    answer = replies[winner].json()
    assert rows(dsn, ORDERS) == [(answer["order_id"], "client-a", "sicp-2e", winner + 1)]
    assert rows(dsn, ANSWERS) == [("client-a", "key-1", 201, answer)]


def test_two_clients_can_use_the_same_key(dsn: str) -> None:
    client = TestClient(app(dsn))

    first_a = post(client, order(), authorization=b"Bearer token-a")
    first_b = post(client, order(), authorization=b"Bearer token-b")

    assert [first_a.status_code, first_b.status_code] == [201, 201]
    assert rows(dsn, ORDERS) == [
        (first_a.json()["order_id"], "client-a", "sicp-2e", 1),
        (first_b.json()["order_id"], "client-b", "sicp-2e", 1),
    ]
    assert post(client, order(), authorization=b"Bearer token-a").content == first_a.content
    assert post(client, order(), authorization=b"Bearer token-b").content == first_b.content
    assert len(rows(dsn, ORDERS)) == 2


@pytest.mark.parametrize(
    "authorization",
    [
        pytest.param(None, id="no header"),
        pytest.param(b"Bearer", id="no token"),
        pytest.param(b"Basic token-a", id="another scheme"),
        pytest.param(b"Bearer token-c", id="unknown"),
        pytest.param(b"Bearer client-a", id="client id"),
        pytest.param("Bearer tokén-a".encode("latin-1"), id="accent"),
    ],
)
def test_a_missing_or_unknown_token_is_401(dsn: str, authorization: bytes | None) -> None:
    client = TestClient(app(dsn))

    assert_refused(post(client, order(), authorization=authorization), 401, "UNAUTHENTICATED")

    assert rows(dsn, EVERYTHING) == []
    assert post(client, order()).status_code == 201


@pytest.mark.parametrize("client_id", ["client-a", "client-b"])
def test_a_client_id_in_the_body_is_refused(dsn: str, client_id: str) -> None:
    reply = post(TestClient(app(dsn)), order(client_id=client_id))

    assert_invalid_order(reply)
    assert rows(dsn, EVERYTHING) == []


@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param(order(quantity=0), id="quantity zero"),
        pytest.param(order(quantity=1001), id="quantity above the limit"),
        pytest.param(order(quantity=2**31), id="quantity above integer"),
        pytest.param(order(quantity=1.5), id="quantity fraction"),
        pytest.param(order(quantity="2"), id="quantity string"),
        pytest.param(order(quantity=True), id="quantity true"),
        pytest.param(b'{"book_id": "sicp-2e"}', id="quantity missing"),
        pytest.param(order(""), id="book empty"),
        pytest.param(order("b" * 65), id="book too long"),
        pytest.param(order("sicp_2e"), id="book underscore"),
        pytest.param(order("sicp-2e\n"), id="book newline"),
        pytest.param(order("sicp\x002e"), id="book NUL"),
        pytest.param(order("sicp-٢"), id="book Arabic digit"),
        pytest.param(order(7), id="book number"),
        pytest.param(b'{"quantity": 1}', id="book missing"),
        pytest.param(b"[]", id="not an object"),
        pytest.param(b'{"book_id": ', id="not JSON"),
        pytest.param(b"", id="empty"),
    ],
)
def test_an_invalid_order_is_422_and_does_not_use_up_the_key(dsn: str, invalid: bytes) -> None:
    client = TestClient(app(dsn))

    assert_invalid_order(post(client, invalid))

    assert rows(dsn, EVERYTHING) == []
    assert post(client, order()).status_code == 201
    assert len(rows(dsn, ORDERS)) == 1


@pytest.mark.parametrize(
    "unwritable",
    [
        pytest.param(b'{"book_id": "sicp-2e", "quantity": NaN}', id="NaN"),
        pytest.param(b'{"book_id": "sicp-2e", "quantity": Infinity}', id="Infinity"),
        pytest.param(b'{"book_id": "sicp-2e", "quantity": 1e999}', id="1e999"),
        pytest.param(b'{"book_id": "\\ud800", "quantity": 1}', id="surrogate"),
        pytest.param(b'{"book_id": "sicp-2e", "quantity": [NaN]}', id="NaN in a list"),
        pytest.param(
            b'{"book_id": "sicp-2e", "quantity": 1, "note": NaN}', id="NaN in another field"
        ),
        pytest.param(b'{"book_id": "sicp-2e", "quantity": 1, "\\ud800": 1}', id="field name"),
        pytest.param(b'{"book_id": "sicp-2e", "quantity": {"\\ud800": 1}}', id="inner field name"),
    ],
)
def test_an_order_that_cannot_be_echoed_is_422_not_500(dsn: str, unwritable: bytes) -> None:
    client = TestClient(app(dsn), raise_server_exceptions=False)

    reply = post(client, unwritable)

    assert_invalid_order(reply)
    json.loads(reply.content, parse_constant=pytest.fail)
    assert rows(dsn, EVERYTHING) == []
    assert post(client, order()).status_code == 201
    assert len(rows(dsn, ORDERS)) == 1


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(
            "CREATE TRIGGER broken BEFORE INSERT ON idempotency_keys"
            " FOR EACH ROW EXECUTE FUNCTION fail()",
            id="at the key",
        ),
        pytest.param(
            "CREATE TRIGGER broken BEFORE INSERT ON orders FOR EACH ROW EXECUTE FUNCTION fail()",
            id="at the order",
        ),
        pytest.param(
            "CREATE TRIGGER broken BEFORE INSERT OR UPDATE ON idempotency_keys"
            " FOR EACH ROW WHEN (NEW.response_body IS NOT NULL) EXECUTE FUNCTION fail()",
            id="at the answer",
        ),
        pytest.param(
            "CREATE CONSTRAINT TRIGGER broken AFTER INSERT ON orders"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail()",
            id="at the commit",
        ),
    ],
)
def test_a_failed_attempt_leaves_the_key_free(dsn: str, broken: LiteralString) -> None:
    client = TestClient(app(dsn), raise_server_exceptions=False)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(
            "CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql"
            " AS $$ BEGIN RAISE EXCEPTION 'broken on purpose'; END $$"
        )
        conn.execute(broken)
        conn.execute(
            "CREATE TRIGGER no_cleaning_up BEFORE DELETE ON idempotency_keys"
            " FOR EACH ROW EXECUTE FUNCTION fail()"
        )

        assert not post(client, order()).is_success
        assert rows(dsn, EVERYTHING) == []

        conn.execute("DROP FUNCTION fail() CASCADE")

    retry = post(client, order())
    assert retry.status_code == 201
    assert rows(dsn, ORDERS) == [(retry.json()["order_id"], "client-a", "sicp-2e", 1)]
    assert rows(dsn, ANSWERS) == [("client-a", "key-1", 201, retry.json())]


def test_a_key_without_an_answer_is_409(dsn: str) -> None:
    client = TestClient(app(dsn))
    assert post(client, order()).status_code == 201
    with psycopg.connect(dsn) as conn:
        emptied = conn.execute(
            "UPDATE idempotency_keys SET response_code = NULL, response_body = NULL"
        )
        assert emptied.rowcount == 1
    before = rows(dsn, EVERYTHING)

    assert_refused(post(client, order()), 409, "REQUEST_IN_PROGRESS")

    assert rows(dsn, EVERYTHING) == before
