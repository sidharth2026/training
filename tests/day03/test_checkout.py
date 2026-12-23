"""A3.3: POST /orders charges each order at most once and claims only what it has evidence for."""

import asyncio
import json
import socket
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from typing import LiteralString
from urllib.parse import quote, unquote

import httpx
import psycopg
import pytest
import uvicorn
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.testclient import TestClient
from psycopg.rows import TupleRow
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from training.day03.paystub import app as paystub_app
from training.day03.paystub import state as paystub_state

type Database = psycopg.Connection[TupleRow]

CLIENTS = {"token-a": "client-a", "token-b": "client-b", "token-c": "north:7/é"}
PRICES = {"sicp-2e": 49_900, "taocp-1": 5_000_000_000}
CHARGE = {"amount_minor": 49_900, "currency": "INR"}
PAYMENT_KEY = "client-a:key-1"
VISIBLE_ASCII = bytes(range(0x21, 0x7F))
ANSWER_CODES = {"paid": 201, "payment_failed": 402, "payment_unknown": 202}
ONE_ATTEMPT = [("POST", PAYMENT_KEY), ("GET", PAYMENT_KEY)]

ORDERS: LiteralString = """
    SELECT order_id, status, charge_id FROM orders ORDER BY order_id
"""
PAYMENTS: LiteralString = """
    SELECT client_id, book_id, quantity, amount_minor, payment_key FROM orders ORDER BY order_id
"""
RECONCILIATIONS: LiteralString = """
    SELECT order_id FROM payment_reconciliations ORDER BY order_id
"""
ANSWERS: LiteralString = """
    SELECT client_id, key, response_code, response_body
    FROM idempotency_keys ORDER BY client_id, key
"""
EVERYTHING: LiteralString = """
    SELECT 'order', o::text FROM orders o
    UNION ALL
    SELECT 'key', k::text FROM idempotency_keys k
    UNION ALL
    SELECT 'reconciliation', r::text FROM payment_reconciliations r
    ORDER BY 1, 2
"""
BLOCKED: LiteralString = """
    SELECT count(*) FROM pg_stat_activity
    WHERE application_name = current_schema() AND wait_event_type = 'Lock'
"""
CONNECTIONS: LiteralString = """
    SELECT state, xact_start IS NOT NULL, query FROM pg_stat_activity
    WHERE application_name = current_schema()
"""


async def silence(scope: Scope, receive: Receive, send: Send) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass


async def broken_connection(scope: Scope, receive: Receive, send: Send) -> None:
    headers = [(b"content-length", b"100")]
    await send({"type": "http.response.start", "status": 201, "headers": headers})


def status(code: int) -> ASGIApp:
    return JSONResponse({"detail": "scripted"}, status_code=code)


class Provider:
    def __init__(self) -> None:
        self.url = ""
        self.reset()

    def reset(self) -> None:
        paystub_state.update(mode="ok", charges={})
        self.calls: list[tuple[str, str]] = []
        self.bodies: list[object] = []
        self.posts: list[ASGIApp] = []
        self.lookups: list[ASGIApp] = []
        self.during: Callable[[str], None] | None = None

    def set_fault(self, mode: str) -> None:
        reply = httpx.post(
            f"{self.url}/faults", json={"mode": mode}, timeout=5, trust_env=False, verify=False
        )
        assert reply.json() == {"mode": mode}

    @property
    def charges(self) -> dict[str, dict[str, object]]:
        recorded: dict[str, dict[str, object]] = paystub_state["charges"]
        return recorded

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["path"] == "/faults":
            await paystub_app(scope, receive, send)
            return
        request = Request(scope, receive)
        body = await request.body()
        unread: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive_again() -> Message:
            return unread.pop() if unread else await receive()

        method = request.method
        if method == "POST":
            key = request.headers.get("idempotency-key", "")
            self.bodies.append(json.loads(body))
        else:
            key = unquote(scope["raw_path"].decode("ascii")).removeprefix("/charges/")
        self.calls.append((method, key))
        if self.during is not None:
            await asyncio.to_thread(self.during, method)
        script = self.posts if method == "POST" else self.lookups
        answer: ASGIApp = script.pop(0) if script else paystub_app
        await answer(scope, receive_again, send)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Shop:
    def __init__(self, dsn: str, url: str, clients: ExitStack[bool | None]) -> None:
        self.dsn = dsn
        self.url = url
        self.clients = clients
        self.naps: list[float] = []

    def nap(self, seconds: float) -> None:
        self.naps.append(seconds)
        if len(self.naps) > 10:
            raise RuntimeError("the attempts do not stop")

    def open(
        self,
        *,
        prices: Mapping[str, int] = PRICES,
        read_timeout: float = 8,
        url: str | None = None,
        raise_server_exceptions: bool = True,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
    ) -> TestClient:
        from training.day03.checkout import create_app

        client = httpx.Client(
            base_url=url or self.url,
            timeout=httpx.Timeout(8, read=read_timeout),
            trust_env=False,
            verify=False,
        )
        self.clients.enter_context(client)
        app = create_app(self.dsn, CLIENTS, prices, client, clock=clock, sleep=sleep or self.nap)
        return TestClient(app, raise_server_exceptions=raise_server_exceptions)


@contextmanager
def serving(app: ASGIApp) -> Iterator[str]:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="critical"))
        thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
        thread.start()
        try:
            give_up = time.monotonic() + 5
            while not server.started:
                assert time.monotonic() < give_up, "the provider did not start"
                time.sleep(0.005)
            yield url
        finally:
            server.should_exit = True
            server.force_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "the provider did not stop"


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
def shop(dsn: str, provider: Provider) -> Iterator[Shop]:
    with ExitStack() as clients:
        yield Shop(dsn, provider.url, clients)


def rows(db: Database, query: LiteralString) -> list[TupleRow]:
    return db.execute(query).fetchall()


def order(book_id: object = "sicp-2e", quantity: object = 1, **others: object) -> bytes:
    return json.dumps({"book_id": book_id, "quantity": quantity, **others}).encode()


def post(
    client: TestClient,
    content: bytes,
    key: bytes | None = b"key-1",
    token: str | None = "token-a",
) -> httpx.Response:
    headers = [(b"Content-Type", b"application/json")]
    if key is not None:
        headers.append((b"Idempotency-Key", key))
    if token is not None:
        headers.append((b"Authorization", f"Bearer {token}".encode()))
    reply: httpx.Response = client.post("/orders", content=content, headers=headers)
    return reply


def race(dsn: str, db: Database, clients: list[TestClient], content: bytes) -> list[httpx.Response]:
    start = threading.Barrier(len(clients), timeout=10)

    def send(client: TestClient) -> httpx.Response:
        start.wait()
        return post(client, content)

    pool = ThreadPoolExecutor(max_workers=len(clients))
    try:
        with psycopg.connect(dsn) as gate:
            gate.execute("LOCK TABLE orders, idempotency_keys IN SHARE ROW EXCLUSIVE MODE")
            replies = [pool.submit(send, client) for client in clients]
            give_up = time.monotonic() + 5
            while time.monotonic() < give_up and not any(reply.done() for reply in replies):
                if db.execute(BLOCKED).fetchone() == (len(clients),):
                    break
        return [reply.result(timeout=20) for reply in replies]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def assert_settled(
    db: Database, reply: httpx.Response, outcome: str, charge_id: object = None, key: str = "key-1"
) -> None:
    [(order_id, *recorded)] = rows(db, ORDERS)
    assert recorded == [outcome, charge_id]
    assert reply.status_code == ANSWER_CODES[outcome]
    assert reply.json() == {"order_id": order_id, "status": outcome}
    assert rows(db, RECONCILIATIONS) == ([(order_id,)] if outcome == "payment_unknown" else [])
    assert rows(db, ANSWERS) == [("client-a", key, ANSWER_CODES[outcome], reply.json())]


def assert_refused(reply: httpx.Response, status_code: int, code: str) -> None:
    assert reply.status_code == status_code
    refusal = reply.json()
    assert refusal.keys() == {"code", "detail"}
    assert refusal["code"] == code
    assert isinstance(refusal["detail"], str)


def assert_invalid_order(reply: httpx.Response) -> None:
    assert reply.status_code == 422
    assert "code" not in reply.json()
    assert isinstance(reply.json()["detail"], list)


def test_ok_is_paid_with_one_charge(db: Database, provider: Provider, shop: Shop) -> None:
    provider.set_fault("ok")

    reply = post(shop.open(), order())

    assert provider.charges == {PAYMENT_KEY: {"charge_id": "ch_1", **CHARGE}}
    assert_settled(db, reply, "paid", "ch_1")
    assert provider.bodies == [CHARGE]


def test_fail_before_is_not_paid_with_no_charge(
    db: Database, provider: Provider, shop: Shop
) -> None:
    provider.set_fault("fail_before")

    reply = post(shop.open(), order())

    assert provider.charges == {}
    assert_settled(db, reply, "payment_failed")


def test_fail_after_is_paid_with_one_charge(db: Database, provider: Provider, shop: Shop) -> None:
    provider.set_fault("fail_after")

    reply = post(shop.open(), order())

    assert provider.charges == {PAYMENT_KEY: {"charge_id": "ch_1", **CHARGE}}
    assert_settled(db, reply, "paid", "ch_1")


def test_slow_is_paid_with_one_charge(db: Database, provider: Provider, shop: Shop) -> None:
    provider.set_fault("slow")

    reply = post(shop.open(read_timeout=0.25), order())

    assert provider.charges == {PAYMENT_KEY: {"charge_id": "ch_1", **CHARGE}}
    assert_settled(db, reply, "paid", "ch_1")


def test_paystub_stopped_is_unknown_never_failed(db: Database, shop: Shop) -> None:
    with serving(paystub_app) as url:
        faults = httpx.post(
            f"{url}/faults", json={"mode": "ok"}, timeout=5, trust_env=False, verify=False
        )
        assert faults.status_code == 200

    reply = post(shop.open(url=url), order())

    assert_settled(db, reply, "payment_unknown")
    assert len(shop.naps) == 2


@pytest.mark.parametrize(
    ("posts", "lookups"),
    [
        pytest.param([silence] * 3, [], id="timeout"),
        pytest.param([broken_connection] * 3, [], id="broken connection"),
        pytest.param([status(502)] * 3, [], id="502"),
        pytest.param([status(504)] * 3, [], id="504"),
        pytest.param([status(503), silence, status(503)], [], id="timeout between refusals"),
        pytest.param([silence, status(400)], [], id="timeout then a final refusal"),
        pytest.param([status(400)], [silence], id="lookup timeout"),
        pytest.param([status(400)], [status(500)], id="lookup 500"),
    ],
)
def test_a_timeout_with_no_charge_on_record_is_unknown(
    db: Database, provider: Provider, shop: Shop, posts: list[ASGIApp], lookups: list[ASGIApp]
) -> None:
    provider.posts = list(posts)
    provider.lookups = list(lookups)

    reply = post(shop.open(read_timeout=0.25), order())

    assert provider.charges == {}
    assert_settled(db, reply, "payment_unknown")


@pytest.mark.parametrize(
    "fault",
    [
        pytest.param(silence, id="timeout"),
        pytest.param(status(502), id="502"),
        pytest.param(status(503), id="503"),
        pytest.param(status(504), id="504"),
    ],
)
def test_a_fault_that_clears_is_paid_on_the_next_attempt(
    db: Database, provider: Provider, shop: Shop, fault: ASGIApp
) -> None:
    provider.posts = [fault]

    reply = post(shop.open(read_timeout=0.5), order())

    assert_settled(db, reply, "paid", "ch_1")
    assert provider.calls[:3] == [*ONE_ATTEMPT, ("POST", PAYMENT_KEY)]
    assert provider.bodies == [CHARGE] * 2
    assert len(shop.naps) == 1


@pytest.mark.parametrize("code", [400, 402, 429, 500])
def test_a_refused_charge_is_not_attempted_again(
    db: Database, provider: Provider, shop: Shop, code: int
) -> None:
    provider.posts = [status(code)]

    reply = post(shop.open(), order())

    assert provider.calls == ONE_ATTEMPT
    assert_settled(db, reply, "payment_failed")
    assert shop.naps == []


def test_attempts_stop_at_three(db: Database, provider: Provider, shop: Shop) -> None:
    provider.posts = [status(503)] * 3

    reply = post(shop.open(), order())

    assert provider.calls == ONE_ATTEMPT * 3
    assert provider.bodies == [CHARGE] * 3
    assert_settled(db, reply, "payment_failed")
    assert len(shop.naps) == 2
    assert all(0 <= seconds <= 5 for seconds in shop.naps)


@pytest.mark.parametrize(
    ("posts", "durations", "overrun", "attempts", "outcome"),
    [
        pytest.param([status(503)], [3, 3], 0, 1, "payment_failed", id="in the first attempt"),
        pytest.param(
            [status(504), status(503)],
            [0, 0, 3, 3],
            0,
            2,
            "payment_unknown",
            id="in the second attempt",
        ),
        pytest.param([status(503)] * 2, [], 6, 2, "payment_failed", id="in a wait that overruns"),
    ],
)
def test_attempts_stop_when_the_time_is_up(
    db: Database,
    provider: Provider,
    shop: Shop,
    posts: list[ASGIApp],
    durations: list[float],
    overrun: float,
    attempts: int,
    outcome: str,
) -> None:
    clock = Clock()
    remaining = iter(durations)

    def work(method: str) -> None:
        clock.now += next(remaining, 0)

    def nap(seconds: float) -> None:
        shop.nap(seconds)
        clock.now += seconds + overrun

    provider.posts = list(posts)
    provider.during = work

    reply = post(shop.open(clock=clock, sleep=nap), order())

    assert provider.calls == ONE_ATTEMPT * attempts
    assert len(shop.naps) == attempts - 1
    assert_settled(db, reply, outcome)


@pytest.mark.parametrize(
    ("charged", "found"),
    [
        pytest.param(
            JSONResponse({"charge_id": "ch_9", **CHARGE, "amount_minor": 1}, status_code=201),
            JSONResponse({"charge_id": "ch_9", **CHARGE, "amount_minor": 1}),
            id="another amount",
        ),
        pytest.param(
            JSONResponse({"charge_id": "ch_9", **CHARGE, "currency": "USD"}, status_code=201),
            JSONResponse({"charge_id": "ch_9", **CHARGE, "currency": "USD"}),
            id="another currency",
        ),
        pytest.param(
            JSONResponse(CHARGE, status_code=201), JSONResponse(CHARGE), id="no charge id"
        ),
        pytest.param(
            HTMLResponse("<p>ok</p>", status_code=201), HTMLResponse("<p>ok</p>"), id="not JSON"
        ),
        pytest.param(JSONResponse({}, status_code=201), status(404), id="nothing on record"),
        pytest.param(
            status(400),
            JSONResponse({"charge_id": "ch_9", **CHARGE, "amount_minor": 1}),
            id="another amount found after a refusal",
        ),
    ],
)
def test_a_charge_for_another_amount_is_unknown(
    db: Database, provider: Provider, shop: Shop, charged: ASGIApp, found: ASGIApp
) -> None:
    provider.posts = [charged]
    provider.lookups = [found]

    reply = post(shop.open(), order())

    assert provider.calls == ONE_ATTEMPT
    assert_settled(db, reply, "payment_unknown")


def test_no_transaction_is_open_during_a_call_to_paystub(
    db: Database, provider: Provider, shop: Shop
) -> None:
    seen: list[tuple[str, list[TupleRow]]] = []

    def look(method: str) -> None:
        give_up = time.monotonic() + 1
        while (connections := rows(db, CONNECTIONS)) and time.monotonic() < give_up:
            time.sleep(0.01)
        seen.append((method, connections))

    provider.posts = [status(503), status(504)]
    provider.during = look

    reply = post(shop.open(), order())

    assert seen[:5] == [("POST", []), ("GET", []), ("POST", []), ("GET", []), ("POST", [])]
    assert all(connections == [] for _, connections in seen)
    assert_settled(db, reply, "paid", "ch_1")


@pytest.mark.parametrize(
    ("token", "key", "payment_key"),
    [
        pytest.param("token-a", b"cart-881-1", "client-a:cart-881-1", id="ordinary"),
        pytest.param(
            "token-a", b"Az09_.-~:/?#%+", "client-a:Az09_.-~%3A%2F%3F%23%25%2B", id="encoded"
        ),
        pytest.param("token-c", b"cart:1", "north%3A7%2F%C3%A9:cart%3A1", id="client id"),
        pytest.param(
            "token-a", b"%" * 200, "client-a:" + "%25" * 200, id="longest key, all encoded"
        ),
    ],
)
def test_paystub_receives_the_clients_key(
    db: Database, provider: Provider, shop: Shop, token: str, key: bytes, payment_key: str
) -> None:
    reply = post(shop.open(), order(), key=key, token=token)

    assert reply.status_code == 201
    assert provider.calls[0] == ("POST", payment_key)
    assert provider.charges.keys() == {payment_key}
    assert [row[-1] for row in rows(db, PAYMENTS)] == [payment_key]


def test_two_clients_with_the_same_key_are_both_charged(
    db: Database, provider: Provider, shop: Shop
) -> None:
    client = shop.open()

    first_a = post(client, order(), token="token-a")
    first_b = post(client, order(), token="token-b")

    assert [first_a.status_code, first_b.status_code] == [201, 201]
    assert provider.charges == {
        "client-a:key-1": {"charge_id": "ch_1", **CHARGE},
        "client-b:key-1": {"charge_id": "ch_2", **CHARGE},
    }
    assert rows(db, ORDERS) == [
        (first_a.json()["order_id"], "paid", "ch_1"),
        (first_b.json()["order_id"], "paid", "ch_2"),
    ]


@pytest.mark.parametrize(
    "key",
    [
        pytest.param(b"cart/881", id="slash"),
        pytest.param(b"cart?881", id="question mark"),
        pytest.param(b"cart#881", id="hash"),
        pytest.param(b"cart%2F881", id="percent"),
        pytest.param(VISIBLE_ASCII, id="every character"),
    ],
)
def test_a_key_with_url_characters_is_found_again(
    db: Database, provider: Provider, shop: Shop, key: bytes
) -> None:
    provider.set_fault("fail_after")
    payment_key = f"client-a:{quote(key.decode(), safe='')}"

    reply = post(shop.open(), order(), key=key)

    assert provider.calls[:2] == [("POST", payment_key), ("GET", payment_key)]
    assert provider.charges == {payment_key: {"charge_id": "ch_1", **CHARGE}}
    assert_settled(db, reply, "paid", "ch_1", key=key.decode())


@pytest.mark.parametrize(
    ("posts", "code"),
    [
        pytest.param([], 201, id="paid"),
        pytest.param([status(400)], 402, id="not paid"),
        pytest.param([status(504)] * 3, 202, id="unknown"),
    ],
)
def test_a_repeat_gets_the_same_answer_and_charges_nothing(
    db: Database, provider: Provider, shop: Shop, posts: list[ASGIApp], code: int
) -> None:
    client = shop.open()
    provider.posts = list(posts)
    first = post(client, order())
    assert first.status_code == code
    before = rows(db, EVERYTHING)
    calls = list(provider.calls)
    restarted = shop.open(prices={"sicp-2e": 1})

    for repeat in [post(client, order()), post(client, order()), post(restarted, order())]:
        assert repeat.status_code == code
        assert repeat.content == first.content

    assert provider.calls == calls
    assert rows(db, EVERYTHING) == before


def test_a_repeat_during_the_payment_is_409_and_charges_nothing(
    db: Database, provider: Provider, shop: Shop
) -> None:
    client, restarted = shop.open(), shop.open()
    arrived, release = threading.Event(), threading.Event()

    def hold(method: str) -> None:
        arrived.set()
        release.wait(timeout=5)

    provider.during = hold
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        first = pool.submit(post, client, order())
        assert arrived.wait(timeout=5), "PayStub was not called"
        before = rows(db, EVERYTHING)
        assert [row[1:] for row in rows(db, ORDERS)] == [("payment_pending", None)]
        assert rows(db, PAYMENTS) == [("client-a", "sicp-2e", 1, 49_900, PAYMENT_KEY)]
        assert rows(db, ANSWERS) == [("client-a", "key-1", None, None)]
        assert rows(db, RECONCILIATIONS) == []

        for repeat in [post(client, order()), post(restarted, order())]:
            assert_refused(repeat, 409, "REQUEST_IN_PROGRESS")

        assert rows(db, EVERYTHING) == before
        assert provider.calls == [("POST", PAYMENT_KEY)]
        release.set()
        reply = first.result(timeout=10)
    finally:
        release.set()
        pool.shutdown(wait=False, cancel_futures=True)

    assert_settled(db, reply, "paid", "ch_1")
    assert post(restarted, order()).content == reply.content
    assert provider.bodies == [CHARGE]


def test_fifty_identical_requests_at_once_charge_once(
    dsn: str, db: Database, provider: Provider, shop: Shop
) -> None:
    clients = [shop.open(), shop.open()]

    replies = race(dsn, db, [TestClient(clients[n % 2].app) for n in range(50)], order())

    paid = [reply for reply in replies if reply.status_code == 201]
    assert paid
    assert len({reply.content for reply in paid}) == 1
    for reply in replies:
        if reply not in paid:
            assert_refused(reply, 409, "REQUEST_IN_PROGRESS")
    assert provider.bodies == [CHARGE]
    assert_settled(db, paid[0], "paid", "ch_1")


@pytest.mark.parametrize(
    ("posts", "charges", "broken"),
    [
        pytest.param(
            [],
            1,
            "CREATE TRIGGER broken BEFORE UPDATE ON orders"
            " FOR EACH ROW WHEN (NEW.status = 'paid') EXECUTE FUNCTION fail()",
            id="at a paid order",
        ),
        pytest.param(
            [status(400)],
            0,
            "CREATE TRIGGER broken BEFORE UPDATE ON orders"
            " FOR EACH ROW WHEN (NEW.status = 'payment_failed') EXECUTE FUNCTION fail()",
            id="at an order that is not paid",
        ),
        pytest.param(
            [status(504)] * 3,
            0,
            "CREATE TRIGGER broken BEFORE INSERT ON payment_reconciliations"
            " FOR EACH ROW EXECUTE FUNCTION fail()",
            id="at the reconciliation",
        ),
        pytest.param(
            [],
            1,
            "CREATE TRIGGER broken BEFORE INSERT OR UPDATE ON idempotency_keys"
            " FOR EACH ROW WHEN (NEW.response_code = 201) EXECUTE FUNCTION fail()",
            id="at the answer",
        ),
        pytest.param(
            [],
            1,
            "CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON orders"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW"
            " WHEN (NEW.status = 'paid') EXECUTE FUNCTION fail()",
            id="at the commit",
        ),
    ],
)
def test_a_failure_to_record_the_outcome_leaves_the_order_pending(
    db: Database,
    provider: Provider,
    shop: Shop,
    posts: list[ASGIApp],
    charges: int,
    broken: LiteralString,
) -> None:
    client = shop.open(raise_server_exceptions=False)
    provider.posts = list(posts)
    db.execute(
        "CREATE FUNCTION fail() RETURNS trigger LANGUAGE plpgsql"
        " AS $$ BEGIN RAISE EXCEPTION 'broken on purpose'; END $$"
    )
    db.execute(broken)

    reply = post(client, order())

    db.execute("DROP FUNCTION fail() CASCADE")
    assert reply.status_code not in ANSWER_CODES.values()
    assert len(provider.charges) == charges
    assert [row[1:] for row in rows(db, ORDERS)] == [("payment_pending", None)]
    assert rows(db, RECONCILIATIONS) == []
    assert rows(db, ANSWERS) == [("client-a", "key-1", None, None)]
    before = rows(db, EVERYTHING)
    calls = list(provider.calls)

    for repeat in [post(client, order()), post(shop.open(), order())]:
        assert_refused(repeat, 409, "REQUEST_IN_PROGRESS")

    assert provider.calls == calls
    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize(
    ("book_id", "quantity", "amount"),
    [
        pytest.param("sicp-2e", 1, 49_900, id="one"),
        pytest.param("sicp-2e", 3, 149_700, id="three"),
        pytest.param("taocp-1", 1000, 5_000_000_000_000, id="more than an integer holds"),
    ],
)
def test_the_amount_is_the_price_times_the_quantity(
    db: Database, provider: Provider, shop: Shop, book_id: str, quantity: int, amount: int
) -> None:
    reply = post(shop.open(), order(book_id, quantity))

    assert provider.bodies == [{"amount_minor": amount, "currency": "INR"}]
    assert rows(db, PAYMENTS) == [("client-a", book_id, quantity, amount, PAYMENT_KEY)]
    assert_settled(db, reply, "paid", "ch_1")


@pytest.mark.parametrize(
    ("content", "key", "token", "status_code", "code"),
    [
        pytest.param(order(), None, "token-a", 400, "IDEMPOTENCY_KEY_MISSING", id="no key"),
        pytest.param(order(), b"a b", "token-a", 400, "IDEMPOTENCY_KEY_INVALID", id="bad key"),
        pytest.param(order(), b"key-2", "token-x", 401, "UNAUTHENTICATED", id="unknown token"),
        pytest.param(order(quantity=0), b"key-2", "token-a", 422, None, id="quantity zero"),
        pytest.param(
            b'{"book_id": "sicp-2e", "quantity": NaN}', b"key-2", "token-a", 422, None, id="NaN"
        ),
        pytest.param(order(amount_minor=1), b"key-2", "token-a", 422, None, id="own amount"),
        pytest.param(order("sicp-9e"), b"key-2", "token-a", 422, "UNKNOWN_BOOK", id="no price"),
        pytest.param(
            order(quantity=2), b"key-1", "token-a", 422, "IDEMPOTENCY_KEY_REUSED", id="used key"
        ),
    ],
)
def test_refused_requests_store_nothing_and_charge_nothing(
    db: Database,
    provider: Provider,
    shop: Shop,
    content: bytes,
    key: bytes | None,
    token: str | None,
    status_code: int,
    code: str | None,
) -> None:
    client = shop.open()
    assert post(client, order(), key=b"key-1").status_code == 201
    before = rows(db, EVERYTHING)
    calls = list(provider.calls)

    reply = post(client, content, key=key, token=token)

    if code is None:
        assert_invalid_order(reply)
    else:
        assert_refused(reply, status_code, code)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == calls
    assert post(client, order(), key=b"key-2").status_code == 201
    assert provider.charges.keys() == {"client-a:key-1", "client-a:key-2"}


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
    from training.day03.checkout import create_app

    with (
        httpx.Client(base_url="http://127.0.0.1:9", timeout=timeout, verify=False) as client,
        pytest.raises(ValueError),
    ):
        create_app(base_dsn, CLIENTS, PRICES, client)
