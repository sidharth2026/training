"""A3.5: a client can change only the version of an order that it has read."""

import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from psycopg import sql
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    BLOCKED,
    CHARGE,
    CLIENTS,
    PRICES,
    Database,
    Provider,
    assert_refused,
    order,
    post,
    rows,
    serving,
    status,
)
from training.day03.checkout import create_app
from training.day03.reconciler import reconcile

type Snapshot = dict[str, list[dict[str, Any]]]

STORED = "7 Beach Road\nKochi 682001"
WANTED = "12 MG Road\nBengaluru 560001"
CURRENT = '"3"'
STALE = '"2"'
FOUND = JSONResponse({"charge_id": "ch_9", **CHARGE})


@pytest.fixture
def db(dsn: str) -> Iterator[Database]:
    with psycopg.connect(dsn, autocommit=True, application_name="observer") as conn:
        yield conn


@pytest.fixture(scope="module")
def unused() -> Iterator[httpx.Client]:
    with httpx.Client(base_url="http://127.0.0.1:9", timeout=1, verify=False) as paystub:
        yield paystub


@pytest.fixture
def client(dsn: str, unused: httpx.Client) -> TestClient:
    return TestClient(create_app(dsn, CLIENTS, PRICES, unused))


@pytest.fixture(scope="module")
def provider() -> Iterator[Provider]:
    provider = Provider()
    with serving(provider) as url:
        provider.url = url
        yield provider


@pytest.fixture
def paystub(provider: Provider) -> Iterator[httpx.Client]:
    provider.reset()
    with httpx.Client(base_url=provider.url, timeout=5, trust_env=False, verify=False) as client:
        yield client


@pytest.fixture
def order_id(db: Database) -> int:
    insert(db, address=STORED, version=3)
    target = insert(db, address=STORED, version=3)
    unknown = insert(
        db,
        "client-b",
        address=STORED,
        version=3,
        status="payment_unknown",
        amount_minor=49_900,
        payment_key="client-b:key-1",
    )
    db.execute(
        "INSERT INTO payment_reconciliations (order_id, reason) VALUES (%s, 'timeout')", (unknown,)
    )
    db.execute(
        "INSERT INTO idempotency_keys (client_id, key, request_hash, response_code, response_body)"
        " VALUES ('client-a', 'key-1', 'a', 201, '{}'), ('client-b', 'key-1', 'b', 202, '{}')"
    )
    return target


def insert(db: Database, client_id: str = "client-a", **columns: object) -> int:
    values = {"client_id": client_id, "book_id": "sicp-2e", "quantity": 1, **columns}
    query = sql.SQL("INSERT INTO orders ({}) VALUES ({}) RETURNING order_id").format(
        sql.SQL(", ").join(map(sql.Identifier, values)),
        sql.SQL(", ").join(sql.Placeholder() * len(values)),
    )
    [(order_id,)] = db.execute(query, list(values.values())).fetchall()
    return int(order_id)


def everything(db: Database) -> Snapshot:
    tables = rows(db, "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    query = sql.SQL("SELECT to_jsonb(t) FROM {} t ORDER BY t::text")
    return {
        name: [row for (row,) in db.execute(query.format(sql.Identifier(name)))]
        for (name,) in tables
    }


def edited(before: Snapshot, order_id: int, address: str, version: int) -> Snapshot:
    after = deepcopy(before)
    [row] = [row for row in after["orders"] if row["order_id"] == order_id]
    row.update(address=address, version=version)
    return after


def change(address: object, **others: object) -> bytes:
    return json.dumps({"address": address, **others}).encode()


def send(
    client: TestClient,
    method: str,
    order_id: object,
    *tags: str,
    content: bytes | None = None,
    token: str | None = "token-a",
) -> httpx.Response:
    headers = [("If-Match", tag) for tag in tags]
    if content is not None:
        headers.append(("Content-Type", "application/json"))
    if token is not None:
        headers.append(("Authorization", f"Bearer {token}"))
    reply: httpx.Response = client.request(
        method, f"/orders/{order_id}", content=content, headers=headers
    )
    return reply


def read(client: TestClient, order_id: object, token: str | None = "token-a") -> httpx.Response:
    return send(client, "GET", order_id, token=token)


def patch(
    client: TestClient,
    order_id: object,
    *tags: str,
    content: bytes = change(WANTED),
    token: str | None = "token-a",
) -> httpx.Response:
    return send(client, "PATCH", order_id, *tags, content=content, token=token)


def following(reply: httpx.Response) -> str:
    return f'"{int(reply.headers["etag"].strip(chr(34))) + 1}"'


def assert_same_reply(reply: httpx.Response, other: httpx.Response) -> None:
    assert reply.status_code == other.status_code
    assert reply.content == other.content
    assert reply.headers == other.headers


def statuses[Case](replies: dict[Case, httpx.Response]) -> dict[Case, int]:
    return {case: reply.status_code for case, reply in replies.items()}


def everything_said(reply: httpx.Response) -> str:
    return f"{reply.headers.multi_items()} {reply.text}"


def assert_all_refused[Case](
    replies: dict[Case, httpx.Response], status_code: int, code: str
) -> None:
    assert statuses(replies) == dict.fromkeys(replies, status_code)
    for reply in replies.values():
        assert_refused(reply, status_code, code)


@pytest.mark.parametrize(
    ("columns", "address", "state", "etag"),
    [
        pytest.param({}, None, "placed", '"1"', id="new"),
        pytest.param(
            {
                "address": STORED,
                "version": 12,
                "status": "paid",
                "amount_minor": 49_900,
                "payment_key": "client-a:key-1",
                "charge_id": "ch_1",
            },
            STORED,
            "paid",
            '"12"',
            id="changed",
        ),
    ],
)
def test_an_order_can_be_read_with_its_version(
    db: Database,
    client: TestClient,
    columns: dict[str, object],
    address: str | None,
    state: str,
    etag: str,
) -> None:
    order_id = insert(db, "client-a", **columns)

    reply = read(client, order_id)

    assert reply.status_code == 200
    assert reply.headers["etag"] == etag
    assert reply.json() == {
        "order_id": order_id,
        "book_id": "sicp-2e",
        "quantity": 1,
        "address": address,
        "status": state,
    }


def test_the_current_version_changes_the_address(
    db: Database, client: TestClient, order_id: int
) -> None:
    before = everything(db)
    old = read(client, order_id)

    reply = patch(client, order_id, CURRENT)

    assert reply.status_code == 200
    assert reply.headers["etag"] == '"4"'
    assert reply.json() == {**old.json(), "address": WANTED}
    assert everything(db) == edited(before, order_id, WANTED, 4)
    new = read(client, order_id)
    assert new.status_code == 200
    assert new.headers["etag"] == reply.headers["etag"]
    assert new.json() == reply.json()


@pytest.mark.parametrize(
    "tags",
    [
        pytest.param([STALE, '"4"', '"abc"', '"*"', '"3,3"'], id="another tag"),
        pytest.param(['"03"', '"+3"', '"3.0"'], id="the same number written differently"),
        pytest.param([f'"{2**31}"', f'"{"9" * 30}"'], id="too large for the column"),
    ],
)
def test_a_stale_version_is_412_and_changes_nothing(
    db: Database, client: TestClient, order_id: int, tags: list[str]
) -> None:
    before = everything(db)

    replies = {tag: patch(client, order_id, tag) for tag in tags}

    assert_all_refused(replies, 412, "VERSION_MISMATCH")
    assert everything(db) == before


def test_a_missing_if_match_is_428_and_changes_nothing(
    db: Database, client: TestClient, order_id: int
) -> None:
    before = everything(db)

    reply = patch(client, order_id)

    assert_refused(reply, 428, "IF_MATCH_REQUIRED")
    assert everything(db) == before


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param([("*",)], id="star"),
        pytest.param([('"3", "2"',), ('"2", "3"',), ('"3","3"',)], id="list"),
        pytest.param([('"3"', '"2"'), ('"2"', '"3"')], id="list in two headers"),
        pytest.param([('W/"3"',)], id="weak"),
        pytest.param([("3",), ("'3'",), ('"3',), ('3"',), ('"',), ("",)], id="not quoted"),
    ],
)
def test_a_malformed_if_match_is_400_and_changes_nothing(
    db: Database, client: TestClient, order_id: int, headers: list[tuple[str, ...]]
) -> None:
    before = everything(db)

    replies = {tags: patch(client, order_id, *tags) for tags in headers}

    assert_all_refused(replies, 400, "IF_MATCH_INVALID")
    assert everything(db) == before


@pytest.mark.parametrize("count", [2, 20])
def test_patches_at_once_from_one_version_give_one_success(
    dsn: str,
    db: Database,
    client: TestClient,
    unused: httpx.Client,
    order_id: int,
    count: int,
) -> None:
    clients = [client, TestClient(create_app(dsn, CLIENTS, PRICES, unused))]
    addresses = [f"{n + 1} MG Road" for n in range(count)]
    before = everything(db)

    def save(n: int) -> httpx.Response:
        return patch(
            TestClient(clients[n % 2].app), order_id, CURRENT, content=change(addresses[n])
        )

    pool = ThreadPoolExecutor(max_workers=count)
    try:
        with psycopg.connect(dsn) as gate:
            gate.execute("SELECT 1 FROM orders WHERE order_id = %s FOR UPDATE", (order_id,))
            pending = [pool.submit(save, n) for n in range(count)]
            give_up = time.monotonic() + 5
            while (waiting := rows(db, BLOCKED)) != [(count,)]:
                early = [reply.result() for reply in pending if reply.done()]
                assert early == [], "a request was answered while the order was locked"
                assert time.monotonic() < give_up, f"{waiting} of {count} requests are waiting"
        replies = [reply.result(timeout=15) for reply in pending]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    winners = [n for n, reply in enumerate(replies) if reply.status_code == 200]
    assert len(winners) == 1
    winner = winners[0]
    assert replies[winner].json()["address"] == addresses[winner]
    assert replies[winner].headers["etag"] == '"4"'
    for reply in replies[:winner] + replies[winner + 1 :]:
        assert_refused(reply, 412, "VERSION_MISMATCH")
    assert everything(db) == edited(before, order_id, addresses[winner], 4)


def test_the_version_goes_up_by_one_per_change(db: Database, client: TestClient) -> None:
    order_id = insert(db)
    untouched = everything(db)

    for version, address in enumerate([WANTED, STORED, STORED, WANTED], start=1):
        current = f'"{version}"'
        refused = [
            patch(client, order_id, f'"{version - 1}"'),
            patch(client, order_id),
            patch(client, order_id, "*"),
            patch(client, order_id, current, content=change("")),
        ]
        assert [reply.status_code for reply in refused] == [412, 428, 400, 422]
        assert read(client, order_id).headers["etag"] == current

        reply = patch(client, order_id, current, content=change(address))

        assert reply.status_code == 200
        assert reply.headers["etag"] == f'"{version + 1}"'
        assert everything(db) == edited(untouched, order_id, address, version + 1)


def test_a_repeat_of_a_successful_patch_is_412(
    db: Database, client: TestClient, order_id: int
) -> None:
    first = patch(client, order_id, CURRENT)
    assert first.status_code == 200
    before = everything(db)

    for repeat in [patch(client, order_id, CURRENT), patch(client, order_id, CURRENT)]:
        assert_refused(repeat, 412, "VERSION_MISMATCH")

    assert everything(db) == before
    assert read(client, order_id).json()["address"] == WANTED


@pytest.mark.parametrize(
    ("posts", "outcome", "settlements"),
    [
        pytest.param([], "paid", [], id="paid"),
        pytest.param([status(400)], "payment_failed", [], id="not paid"),
        pytest.param(
            [status(504)] * 3, "payment_unknown", [(FOUND, "paid")], id="unknown, settled as paid"
        ),
        pytest.param(
            [status(504)] * 3,
            "payment_unknown",
            [(status(404), "payment_failed")],
            id="unknown, settled as not paid",
        ),
        pytest.param(
            None,
            "payment_pending",
            [(status(500), "payment_unknown"), (FOUND, "paid")],
            id="abandoned, taken over, settled as paid",
        ),
    ],
)
def test_a_change_of_status_changes_the_version(
    dsn: str,
    db: Database,
    provider: Provider,
    paystub: httpx.Client,
    posts: list[ASGIApp] | None,
    outcome: str,
    settlements: list[tuple[ASGIApp, str]],
) -> None:
    client = TestClient(create_app(dsn, CLIENTS, PRICES, paystub, sleep=lambda seconds: None))
    edits: list[httpx.Response] = []

    def edit() -> None:
        [(order_id,)] = rows(db, "SELECT order_id FROM orders")
        editor = TestClient(client.app)
        tag = read(editor, order_id).headers["etag"]
        edits.append(patch(editor, order_id, tag, content=change(f"{len(edits) + 1} MG Road")))

    def edit_once(method: str) -> None:
        if not edits:
            edit()

    def assert_moved_on(state: str) -> None:
        last = edits[-1]
        assert last.status_code == 200
        order_id = last.json()["order_id"]
        now = read(client, order_id)
        assert now.json() == {**last.json(), "status": state}
        assert now.headers["etag"] == following(last)
        assert_refused(patch(client, order_id, last.headers["etag"]), 412, "VERSION_MISMATCH")
        edit()

    if posts is None:
        insert(db, status=outcome, amount_minor=49_900, payment_key="client-a:key-1")
        db.execute("UPDATE orders SET placed_at = placed_at - interval '1 hour'")
        db.execute(
            "INSERT INTO idempotency_keys (client_id, key, request_hash)"
            " VALUES ('client-a', 'key-1', 'a')"
        )
        edit()
    else:
        provider.posts = list(posts)
        provider.during = edit_once
        paid_for = post(client, order())
        assert edits, "the order could not be read and changed during the payment"
        assert edits[0].status_code == 200
        assert edits[0].json()["status"] == "payment_pending"
        assert paid_for.json()["status"] == outcome
        assert_moved_on(outcome)

    for answer, state in settlements:
        db.execute("UPDATE payment_reconciliations SET opened_at = opened_at - interval '1 hour'")
        provider.lookups = [answer]
        reconcile(dsn, paystub)
        assert_moved_on(state)


def test_after_a_412_the_client_can_read_and_try_again(
    db: Database, client: TestClient, order_id: int
) -> None:
    before = everything(db)
    seen = read(client, order_id).headers["etag"]
    assert patch(client, order_id, seen, content=change("1 Other Tab")).status_code == 200
    assert_refused(patch(client, order_id, seen), 412, "VERSION_MISMATCH")

    current = read(client, order_id)
    assert current.json()["address"] == "1 Other Tab"
    reply = patch(client, order_id, current.headers["etag"])

    assert reply.status_code == 200
    assert reply.json()["address"] == WANTED
    assert everything(db) == edited(before, order_id, WANTED, 5)


def test_a_412_does_not_give_the_current_version(db: Database, client: TestClient) -> None:
    order_id = insert(db, address=STORED, version=1_903_847_562)
    tags = ['"1"', '"1903847561"', '"1903847563"', '"abc"']

    replies = {tag: patch(client, order_id, tag) for tag in tags}

    assert_all_refused(replies, 412, "VERSION_MISMATCH")
    for reply in replies.values():
        assert "etag" not in reply.headers
        assert "1903847562" not in everything_said(reply)


@pytest.mark.parametrize(
    ("tags", "address", "allowed"),
    [
        pytest.param([CURRENT], WANTED, {404}, id="matching"),
        pytest.param([STALE], WANTED, {404}, id="stale"),
        pytest.param([], WANTED, {404, 428}, id="missing"),
        pytest.param(["*"], WANTED, {404, 400}, id="malformed"),
        pytest.param([CURRENT], "", {404, 422}, id="matching, invalid address"),
    ],
)
def test_another_clients_order_looks_like_none_at_all(
    db: Database, client: TestClient, tags: list[str], address: str, allowed: set[int]
) -> None:
    order_id = insert(db, "client-b", address=STORED, version=3)
    assert read(client, order_id, token="token-b").status_code == 200
    before = everything(db)

    hidden_read = send(client, "GET", order_id, *tags)
    hidden_patch = patch(client, order_id, *tags, content=change(address))

    assert everything(db) == before
    db.execute("DELETE FROM orders")
    assert_same_reply(hidden_read, send(client, "GET", order_id, *tags))
    assert_same_reply(hidden_patch, patch(client, order_id, *tags, content=change(address)))
    assert_refused(hidden_read, 404, "ORDER_NOT_FOUND")
    assert hidden_patch.status_code in allowed
    if hidden_patch.status_code == 404:
        assert_refused(hidden_patch, 404, "ORDER_NOT_FOUND")


@pytest.mark.parametrize("token", [None, "token-x"])
def test_an_unknown_token_is_401(db: Database, client: TestClient, token: str | None) -> None:
    order_id = insert(db, address=STORED, version=3)
    before = everything(db)

    refused_read = read(client, order_id, token=token)
    refused_patch = patch(client, order_id, CURRENT, token=token)

    assert_refused(refused_read, 401, "UNAUTHENTICATED")
    assert_refused(refused_patch, 401, "UNAUTHENTICATED")
    assert everything(db) == before
    db.execute("DELETE FROM orders")
    assert_same_reply(refused_read, read(client, order_id, token=token))
    assert_same_reply(refused_patch, patch(client, order_id, CURRENT, token=token))


@pytest.mark.parametrize(
    "contents",
    [
        pytest.param(
            [change(""), change("  "), change("\n"), change("\u00a0\u3000")], id="nothing visible"
        ),
        pytest.param([change("x" * 501)], id="501 characters"),
        pytest.param([change("12 MG Road\x00")], id="NUL"),
        pytest.param(
            [change(f"12 MG Road{control}2") for control in "\t\r\x1b\x7f\x9b"],
            id="control character",
        ),
        pytest.param(
            [change("12 MG Road\ud800"), change(WANTED, **{"\ud800": 1})], id="unpaired surrogate"
        ),
        pytest.param(
            [change(value) for value in (None, 12, True, float("nan"), [WANTED])], id="not a string"
        ),
        pytest.param(
            [b"{}", change(WANTED, status="paid"), change(WANTED, version=9)], id="other fields"
        ),
        pytest.param(
            [b"null", b'"12 MG Road"', b'{"address": "12 MG Road"', b"address=12", b""],
            id="not a JSON object",
        ),
    ],
)
def test_an_invalid_address_is_422_and_changes_nothing(
    db: Database, client: TestClient, order_id: int, contents: list[bytes]
) -> None:
    before = everything(db)

    replies = {content: patch(client, order_id, CURRENT, content=content) for content in contents}

    assert statuses(replies) == dict.fromkeys(contents, 422)
    for reply in replies.values():
        assert "code" not in reply.json()
        assert isinstance(reply.json()["detail"], list)
    assert everything(db) == before


def test_an_address_is_kept_exactly(db: Database, client: TestClient, order_id: int) -> None:
    before = everything(db)
    addresses = [
        "x",
        "\U0001d11e" * 500,
        "  12 MG Road \n\n Bengaluru \n",
        "Cafe\u0301, Caf\u00e9, \ufb01rst floor",
        "\u0d05\u0d35\u0d28\u0d4d\u200d",
        'O\'Neil "B" \\n %s {} <b>&amp;</b>; --',
    ]

    for version, address in enumerate(addresses, start=3):
        reply = patch(client, order_id, f'"{version}"', content=change(address))

        assert (address, reply.status_code) == (address, 200)
        assert reply.json()["address"] == address
        assert read(client, order_id).json()["address"] == address
        assert everything(db) == edited(before, order_id, address, version + 1)


def test_an_address_never_appears_in_an_error(client: TestClient, order_id: int) -> None:
    another_clients = order_id + 1
    invalid = [
        change("Bengaluru " * 51),
        change("Bengaluru\x00"),
        change("Bengaluru\ud800"),
        change([WANTED]),
        change(WANTED, note=1),
        b'{"adress": "Bengaluru"}',
        b'"Bengaluru"',
        b'{"address": "Bengaluru',
    ]

    replies = {
        "stale": patch(client, order_id, STALE),
        "missing": patch(client, order_id),
        "malformed": patch(client, order_id, "*"),
        "another client's": patch(client, another_clients, CURRENT),
        "unknown token": patch(client, order_id, CURRENT, token="token-x"),
        **{str(body): patch(client, order_id, CURRENT, content=body) for body in invalid},
    }

    assert list(statuses(replies).values()) == [412, 428, 400, 404, 401] + [422] * len(invalid)
    for reply in replies.values():
        assert "Bengaluru" not in everything_said(reply)
        assert "Kochi" not in everything_said(reply)


@pytest.mark.parametrize(
    ("state", "answer", "refused", "charge_id"),
    [
        pytest.param("payment_unknown", (202, "{}"), "paid", "ch_9", id="settlement"),
        pytest.param("payment_pending", (None, None), "payment_unknown", None, id="take-over"),
    ],
)
def test_an_address_never_reaches_the_reconcilers_log(
    dsn: str,
    db: Database,
    provider: Provider,
    paystub: httpx.Client,
    caplog: pytest.LogCaptureFixture,
    state: str,
    answer: tuple[int | None, str | None],
    refused: str,
    charge_id: str | None,
) -> None:
    order_id = insert(
        db, address=STORED, status=state, amount_minor=49_900, payment_key="client-a:key-1"
    )
    db.execute("UPDATE orders SET placed_at = placed_at - interval '1 hour'")
    db.execute(
        "INSERT INTO idempotency_keys (client_id, key, request_hash, response_code, response_body)"
        " VALUES ('client-a', 'key-1', 'a', %s, %s)",
        answer,
    )
    if state == "payment_unknown":
        db.execute(
            "INSERT INTO payment_reconciliations (order_id, reason) VALUES (%s, 'timeout')",
            (order_id,),
        )
    db.execute(
        sql.SQL("ALTER TABLE orders ADD CONSTRAINT refused CHECK (status <> {}) NOT VALID").format(
            sql.Literal(refused)
        )
    )
    with pytest.raises(psycopg.IntegrityError) as refusal:
        db.execute("UPDATE orders SET status = %s, charge_id = %s", (refused, charge_id))
    assert refusal.value.diag.constraint_name == "refused"
    assert STORED in str(refusal.value.diag.message_detail)
    provider.lookups = [FOUND]
    caplog.set_level("DEBUG")

    reconcile(dsn, paystub)

    assert rows(db, "SELECT status FROM orders") == [(state,)]
    assert "ERROR" in {record.levelname for record in caplog.records}
    for line in STORED.splitlines():
        assert line not in caplog.text


@pytest.mark.parametrize(
    "odd_ids",
    [
        pytest.param(
            ["0", "-{}", "{}.5", "{}abc", "abc", "%C2%B3", "{}%00"], id="not a positive integer"
        ),
        pytest.param(
            [str(2**63 - 1), str(2**63), "9" * 30, "-" + "9" * 30, "9" * 5000], id="large"
        ),
    ],
)
def test_an_odd_order_id_is_never_a_500(
    db: Database, client: TestClient, order_id: int, odd_ids: list[str]
) -> None:
    before = everything(db)

    for odd_id in [odd_id.format(order_id) for odd_id in odd_ids]:
        assert (odd_id, read(client, odd_id).status_code) in {(odd_id, 404), (odd_id, 422)}
        changed = patch(client, odd_id, CURRENT)
        assert (odd_id, changed.status_code) in {(odd_id, 404), (odd_id, 422)}

    assert everything(db) == before
