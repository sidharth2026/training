"""A6.3: money moves only if a second person agreed to exactly this payment, and only once."""

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from types import TracebackType
from typing import Any, LiteralString, NamedTuple, Self

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from psycopg import errors, sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import TupleRow
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    BLOCKED,
    CONNECTIONS,
    Provider,
    assert_refused,
    broken_connection,
    rows,
    serving,
    silence,
    status,
)
from tests.day04.test_purchases import FAIL, is_logged
from training.day02.transactions import Conn
from training.day05.canonical import canonical_json
from training.day06.tokens import TokenSigner, verify

type Claim = dict[str, Any]

AMOUNT = 420_000
MAX_AMOUNT = 9007199254740991
LOGINS = {
    "login-asha": "asha",
    "login-asha-phone": "asha",
    "login-ravi": "ravi",
    "login-meera": "meera",
    "login-kiran": "kiran",
}
LIMITS = {"asha": 1_000_000, "ravi": 1_000_000, "meera": 1_000_000}
KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
STRANGER = Ed25519PrivateKey.from_private_bytes(bytes(range(33, 65)))
KID = "payouts-4711"
KEYS = {KID: KEY.public_key()}
SIGNER = TokenSigner(KEY, KID)
CHARGE = {"amount_minor": AMOUNT, "currency": "INR"}
NOT_AWAITING = "CLAIM_NOT_AWAITING_APPROVAL"
SPENT = "APPROVAL_SPENT_EXPIRED_OR_UNKNOWN"
NO_MATCH = "REQUEST_DOES_NOT_MATCH_APPROVAL"
CHANGED_SINCE = "CLAIM_CHANGED_SINCE_APPROVAL"

EVERYTHING: LiteralString = """
    SELECT 'claim', c::text FROM claims c
    UNION ALL
    SELECT 'approval', a::text FROM approvals a
    ORDER BY 1, 2
"""
APPROVALS: LiteralString = """
    SELECT approval_id, claim_id, request_hash, approver, spent_by, outcome, charge_id,
           spent_at IS NOT NULL, settled_at IS NOT NULL,
           spent_at IS NULL AND clock_timestamp() < expires_at
    FROM approvals ORDER BY approved_at
"""
LIVE_FOR_EACH_CLAIM: LiteralString = """
    SELECT count(*) FROM approvals
    WHERE spent_at IS NULL AND clock_timestamp() < expires_at GROUP BY claim_id
"""
EXPIRE: LiteralString = """
    UPDATE approvals SET expires_at = clock_timestamp() - interval '1 second'
    WHERE spent_at IS NULL
"""
ONE_HOUR_PASSES: LiteralString = """
    UPDATE approvals SET approved_at = approved_at - interval '1 hour',
        expires_at = expires_at - interval '1 hour', spent_at = spent_at - interval '1 hour',
        settled_at = settled_at - interval '1 hour'
"""
EXPIRES_SOON: LiteralString = """
    UPDATE approvals SET expires_at = clock_timestamp() + interval '0.8 seconds'
"""
STILL_LIVE: LiteralString = """
    SELECT count(*) FROM approvals WHERE clock_timestamp() < expires_at
"""
HOLD_THE_CLAIM: LiteralString = "SELECT 1 FROM claims FOR UPDATE"
HOLD_THE_APPROVAL: LiteralString = "SELECT 1 FROM approvals FOR UPDATE"
HOLD_NEW_CLAIMS: LiteralString = "LOCK TABLE claims IN SHARE ROW EXCLUSIVE MODE"
HOLD_THE_PAUSE: LiteralString = "SELECT pg_advisory_xact_lock(hashtext(current_schema()))"
PAUSE_AFTER_THE_SPEND: LiteralString = """
    CREATE FUNCTION pause() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        PERFORM pg_advisory_xact_lock(hashtext(current_schema()));
        RETURN NULL;
    END $$;
    CREATE TRIGGER paused AFTER UPDATE ON approvals FOR EACH ROW
    WHEN (OLD.spent_at IS NULL AND NEW.spent_at IS NOT NULL) EXECUTE FUNCTION pause()
"""
EDIT_RIGHT_AFTER_THE_SPEND: LiteralString = """
    CREATE FUNCTION edit() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        UPDATE claims SET amount_minor = 4200000, claimant = 'ravi' WHERE claim_id = NEW.claim_id;
        RETURN NULL;
    END $$;
    CREATE CONSTRAINT TRIGGER edited AFTER UPDATE ON claims DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW WHEN (OLD.state = 'approved' AND NEW.state = 'paying') EXECUTE FUNCTION edit()
"""
NOTE_THE_ISOLATION: LiteralString = """
    CREATE TABLE noted (state text, isolation text);
    CREATE FUNCTION note() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        INSERT INTO noted VALUES (NEW.state, current_setting('transaction_isolation'));
        RETURN NULL;
    END $$;
    CREATE TRIGGER noted AFTER INSERT OR UPDATE ON claims
    FOR EACH ROW EXECUTE FUNCTION note()
"""
SKIP: LiteralString = """
    CREATE FUNCTION skip() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NULL; END $$
"""

at_every_default_isolation_level = pytest.mark.parametrize(
    "level", ["read committed", "repeatable read", "serializable"]
)


class Approval(NamedTuple):
    approval_id: str
    claim_id: str
    request_hash: bytes
    approver: str
    spent_by: str | None
    outcome: str | None
    charge_id: str | None
    spent: bool
    settled: bool
    live: bool


class Service(NamedTuple):
    app: ASGIApp
    raises: bool


class Company:
    def __init__(self, dsn: str, url: str, clients: ExitStack[bool | None]) -> None:
        self.dsn = dsn
        self.url = url
        self.clients = clients

    def paystub(self, timeout: httpx.Timeout, url: str | None = None) -> httpx.Client:
        client = httpx.Client(
            base_url=url or self.url, timeout=timeout, trust_env=False, verify=False
        )
        return self.clients.enter_context(client)

    def open(
        self,
        *,
        dsn: str | None = None,
        url: str | None = None,
        read_timeout: float = 8,
        timeout: httpx.Timeout | None = None,
        clients: Mapping[str, str] = LOGINS,
        limits: Mapping[str, int] = LIMITS,
        signer: TokenSigner = SIGNER,
        keys: Mapping[str, Ed25519PublicKey] = KEYS,
        sleep: Callable[[float], None] = lambda seconds: None,
        raise_server_exceptions: bool = True,
        **settings: Any,
    ) -> Service:
        from training.day06.api import create_app

        paystub = self.paystub(timeout or httpx.Timeout(8, read=read_timeout), url)
        app = create_app(
            dsn or self.dsn, clients, limits, signer, keys, paystub, sleep=sleep, **settings
        )
        return Service(app, raise_server_exceptions)


class Line:
    def __init__(self, dsn: str, db: Conn, hold: LiteralString) -> None:
        self.db = db
        self.gate = psycopg.connect(dsn)
        self.gate.execute(hold)
        self.pool = ThreadPoolExecutor(max_workers=20)
        self.sent: list[Future[Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.gate.close()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def send[T](self, call: Callable[[], T]) -> Future[T]:
        [future] = self.send_all([call])
        return future

    def send_all[T](self, calls: list[Callable[[], T]]) -> list[Future[T]]:
        futures = [self.pool.submit(call) for call in calls]
        self.sent += futures
        give_up = time.monotonic() + 5
        while time.monotonic() < give_up:
            waiting = sum(not sent.done() for sent in self.sent)
            if waiting == 0 or rows(self.db, BLOCKED) == [(waiting,)]:
                break
            time.sleep(0.002)
        return futures

    def let_go(self) -> None:
        self.gate.commit()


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
def company(dsn: str, provider: Provider) -> Iterator[Company]:
    with ExitStack() as clients:
        yield Company(dsn, provider.url, clients)


def with_options(dsn: str, **options: str) -> str:
    given = str(conninfo_to_dict(dsn)["options"])
    added = [f"-c {name}=" + value.replace(" ", r"\ ") for name, value in options.items()]
    return make_conninfo(dsn, options=" ".join([given, *added]))


def call(
    client: Service,
    method: str,
    path: str,
    content: bytes | None = None,
    login: str | None = "login-ravi",
    key: bytes | None = None,
) -> httpx.Response:
    headers = [(b"Content-Type", b"application/json")]
    if key is not None:
        headers.append((b"Idempotency-Key", key))
    if login is not None:
        headers.append((b"Authorization", f"Bearer {login}".encode()))
    testing = TestClient(client.app, raise_server_exceptions=client.raises)
    reply: httpx.Response = testing.request(method, path, content=content, headers=headers)
    return reply


def as_json(value: object) -> bytes:
    return json.dumps(value).encode("ascii")


def submit(
    client: Service,
    amount: object = AMOUNT,
    key: bytes | None = b"key-1",
    login: str = "login-asha",
    **others: object,
) -> httpx.Response:
    content = as_json({"amount_minor": amount, "currency": "INR"} | others)
    return call(client, "POST", "/claims", content, login, key)


def submitted(
    client: Service, amount: int = AMOUNT, key: bytes = b"key-1", login: str = "login-asha"
) -> Claim:
    reply = submit(client, amount, key, login)
    assert reply.status_code == 201
    claim: Claim = reply.json()
    return claim


def screen(client: Service, claim: Claim) -> Claim:
    reply = call(client, "GET", f"/claims/{claim['claim_id']}")
    assert reply.status_code == 200
    shown: Claim = reply.json()
    return shown


def approve(
    client: Service, claim: Claim, login: str = "login-ravi", **others: object
) -> httpx.Response:
    content = as_json({"request_hash": claim["request_hash"]} | others)
    return call(client, "POST", f"/claims/{claim['claim_id']}/approval", content, login)


def approved(client: Service, claim: Claim, login: str = "login-ravi") -> str:
    reply = approve(client, claim, login)
    assert reply.status_code == 201
    token: str = reply.json()["token"]
    return token


def pay(
    client: Service, claim: Claim, token: object, login: str = "login-kiran", **others: object
) -> httpx.Response:
    request = {
        "payee": claim["claimant"],
        "amount_minor": claim["amount_minor"],
        "currency": claim["currency"],
        "approval": token,
    }
    path = f"/claims/{claim['claim_id']}/payment"
    return call(client, "POST", path, as_json(request | others), login)


def approvals(db: Conn) -> list[Approval]:
    return [Approval(*row) for row in rows(db, APPROVALS)]


def states(db: Conn) -> list[str]:
    return [state for (state,) in rows(db, "SELECT state FROM claims ORDER BY submitted_at")]


def live_approvals(db: Conn) -> int:
    return sum(approval.live for approval in approvals(db))


def database_clock(db: Conn) -> datetime:
    [(moment,)] = rows(db, "SELECT clock_timestamp()")
    assert isinstance(moment, datetime)
    return moment


def wait_until_expired(db: Conn) -> None:
    give_up = time.monotonic() + 5
    while rows(db, STILL_LIVE) != [(0,)]:
        assert time.monotonic() < give_up, "the approval does not expire"
        time.sleep(0.01)


def hash_of(claim_id: str, payee: str, amount: int, currency: str = "INR") -> str:
    request = {
        "action": "payout",
        "claim_id": claim_id,
        "payee": payee,
        "amount_minor": amount,
        "currency": currency,
    }
    text = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(b"payout\x00" + text.encode("utf-8")).hexdigest()


def segment(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unsegmented(text: str) -> Any:
    return json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))


def signed(claims: Mapping[str, object], key: Ed25519PrivateKey = KEY, **header: object) -> str:
    whole_header = {"alg": "EdDSA", "kid": KID, "typ": "JWT"} | header
    text = f"{segment(as_json(whole_header))}.{segment(as_json(claims))}"
    return f"{text}.{segment(key.sign(text.encode('ascii')))}"


def claims_of(token: str) -> dict[str, Any]:
    claims: dict[str, Any] = unsegmented(token.split(".")[1])
    return claims


def assert_settled(
    db: Conn, reply: httpx.Response, claim: Claim, token: str, outcome: str | None
) -> Approval:
    code, state = {"paid": (200, "paid"), "not_paid": (402, "submitted"), None: (202, "paying")}[
        outcome
    ]
    [approval] = [one for one in approvals(db) if one.approval_id == claims_of(token)["jti"]]
    assert reply.status_code == code
    assert reply.json() == {
        "claim_id": claim["claim_id"],
        "approval_id": approval.approval_id,
        "state": state,
        "charge_id": approval.charge_id,
    }
    assert (approval.charge_id is not None) == (outcome == "paid")
    assert (approval.spent, approval.outcome) == (True, outcome)
    assert approval.settled == (outcome is not None)
    assert states(db) == [state]
    return approval


def test_a_claim_belongs_to_whoever_is_logged_in(db: Conn, company: Company) -> None:
    client = company.open()
    others: dict[str, Any] = {"claimant": "ravi", "payee": "ravi", "submitted_by": "ravi"}

    first = submit(client, login="login-asha", **others)
    second = submit(client, login="login-ravi", claimant="asha")

    assert [first.status_code, second.status_code] == [201, 201]
    assert [first.json()["claimant"], second.json()["claimant"]] == ["asha", "ravi"]
    ids = [first.json()["claim_id"], second.json()["claim_id"]]
    assert ids[0] != ids[1]
    assert all(re.fullmatch(r"clm-[0-9a-f]{32}", claim_id) for claim_id in ids)
    stored = rows(
        db,
        "SELECT claim_id, claimant, request_key, amount_minor, currency, state"
        " FROM claims ORDER BY submitted_at",
    )
    assert stored == [
        (ids[0], "asha", "key-1", AMOUNT, "INR", "submitted"),
        (ids[1], "ravi", "key-1", AMOUNT, "INR", "submitted"),
    ]


@at_every_default_isolation_level
def test_the_same_submission_twice_is_one_claim(
    dsn: str, db: Conn, company: Company, level: str
) -> None:
    client = company.open(dsn=with_options(dsn, default_transaction_isolation=level))

    with Line(dsn, db, HOLD_NEW_CLAIMS) as line:
        sent = line.send_all([partial(submit, client)] * 10)
        line.let_go()
        replies = [future.result(timeout=20) for future in sent]

    assert {reply.status_code for reply in replies} == {201}
    assert len({reply.content for reply in replies}) == 1
    claim = replies[0].json()
    assert submit(client, login="login-asha-phone", note="again").json() == claim
    approved(client, claim)
    later = submit(client)
    assert (later.status_code, later.json()) == (201, claim | {"state": "approved"})
    assert states(db) == ["approved"]


def test_a_key_reused_for_another_claim_is_refused(dsn: str, db: Conn, company: Company) -> None:
    client = company.open()
    with Line(dsn, db, HOLD_NEW_CLAIMS) as line:
        sent = line.send_all([partial(submit, client, AMOUNT + n % 2) for n in range(6)])
        line.let_go()
        replies = [future.result(timeout=20) for future in sent]

    [(claim_id, amount)] = rows(db, "SELECT claim_id, amount_minor FROM claims")
    for n, reply in enumerate(replies):
        if AMOUNT + n % 2 == amount:
            assert (reply.status_code, reply.json()["claim_id"]) == (201, claim_id)
        else:
            assert_refused(reply, 422, "IDEMPOTENCY_KEY_REUSED")

    db.execute("UPDATE claims SET amount_minor = 4200000")
    before = rows(db, EVERYTHING)
    assert_refused(submit(client, amount), 422, "IDEMPOTENCY_KEY_REUSED")
    assert submit(client, 4_200_000).json()["claim_id"] == claim_id
    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize(
    ("key", "code"),
    [
        pytest.param(None, "IDEMPOTENCY_KEY_MISSING", id="missing"),
        pytest.param(b"", "IDEMPOTENCY_KEY_INVALID", id="empty"),
        pytest.param(b"a b", "IDEMPOTENCY_KEY_INVALID", id="space"),
        pytest.param(b"k" * 201, "IDEMPOTENCY_KEY_INVALID", id="too long"),
    ],
)
def test_a_claim_needs_a_valid_key(
    db: Conn, company: Company, key: bytes | None, code: str
) -> None:
    assert_refused(submit(company.open(), key=key), 400, code)
    assert states(db) == []


@pytest.mark.parametrize(
    ("name", "amount"),
    [
        pytest.param("asha", 1, id="smallest amount"),
        pytest.param('Zo\u00eb "Zed" O\'Brien \\', AMOUNT, id="quotes and an accent"),
        pytest.param("\u5c71\u7530\n\u592a\u90ce\t", AMOUNT, id="other letters and a line break"),
        pytest.param("\U0001f600 </script>", AMOUNT, id="picture and markup"),
        pytest.param("n" * 200, MAX_AMOUNT, id="longest name and highest amount"),
    ],
)
def test_the_screen_shows_exactly_the_bytes_that_are_hashed(
    db: Conn, company: Company, name: str, amount: int
) -> None:
    client = company.open(clients=LOGINS | {"login-asha": name}, limits={"ravi": MAX_AMOUNT})

    claim = submitted(client, amount)
    shown = screen(client, claim)

    request = {
        "action": "payout",
        "claim_id": claim["claim_id"],
        "payee": name,
        "amount_minor": amount,
        "currency": "INR",
    }
    assert shown == claim
    assert shown == {
        "claim_id": claim["claim_id"],
        "claimant": name,
        "amount_minor": amount,
        "currency": "INR",
        "state": "submitted",
        "request": canonical_json(request).decode("utf-8"),
        "request_hash": hash_of(claim["claim_id"], name, amount),
    }
    hashed = b"payout\x00" + shown["request"].encode("utf-8")
    assert shown["request_hash"] == hashlib.sha256(hashed).hexdigest()
    approved(client, shown)
    assert [one.request_hash.hex() for one in approvals(db)] == [shown["request_hash"]]


@pytest.mark.parametrize("login", ["login-asha", "login-asha-phone"])
def test_the_claimant_cannot_approve_their_own_claim(
    db: Conn, company: Company, login: str
) -> None:
    client = company.open()
    claim = submitted(client)
    before = rows(db, EVERYTHING)

    for others in ({}, {"approver": "ravi", "claimant": "ravi", "apr": "ravi"}):
        assert_refused(approve(client, claim, login, **others), 403, "APPROVER_IS_CLAIMANT")

    assert rows(db, EVERYTHING) == before


def test_an_approver_cannot_approve_above_their_limit(db: Conn, company: Company) -> None:
    client = company.open(limits={"ravi": AMOUNT, "meera": 0})
    exact, above = submitted(client, AMOUNT, b"key-1"), submitted(client, AMOUNT + 1, b"key-2")
    smallest = submitted(client, 1, b"key-3")
    before = rows(db, EVERYTHING)

    for claim, login in [
        (above, "login-ravi"),
        (smallest, "login-meera"),
        (smallest, "login-kiran"),
    ]:
        assert_refused(approve(client, claim, login), 403, "ABOVE_LIMIT")
        assert_refused(
            approve(client, claim, login, amount_minor=0, limit=MAX_AMOUNT), 403, "ABOVE_LIMIT"
        )

    assert rows(db, EVERYTHING) == before
    approved(client, exact)
    db.execute("UPDATE claims SET amount_minor = %s WHERE state = 'submitted'", (AMOUNT + 1,))
    assert_refused(approve(client, smallest), 403, "ABOVE_LIMIT")


def test_the_approver_comes_from_the_login_and_not_from_the_body(
    db: Conn, company: Company
) -> None:
    client = company.open()
    first, second = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    somebody_else = {"approver": "meera", "apr": "meera", "name": "meera"}
    the_claimant = {"approver": "asha", "apr": "asha", "name": "asha"}

    replies = [
        approve(client, first, "login-ravi", **somebody_else),
        approve(client, second, "login-ravi", **the_claimant),
    ]

    assert [reply.status_code for reply in replies] == [201, 201]
    assert [claims_of(reply.json()["token"])["apr"] for reply in replies] == ["ravi", "ravi"]
    assert [approval.approver for approval in approvals(db)] == ["ravi", "ravi"]


@pytest.mark.parametrize("while_waiting", [False, True], ids=["before", "while waiting"])
@pytest.mark.parametrize(
    "edit",
    [
        pytest.param("UPDATE claims SET amount_minor = 420001", id="amount"),
        pytest.param("UPDATE claims SET claimant = 'kiran'", id="payee"),
    ],
)
def test_a_claim_that_changed_after_it_was_shown_is_not_approved(
    dsn: str, db: Conn, company: Company, edit: LiteralString, while_waiting: bool
) -> None:
    client = company.open()
    shown = submitted(client)

    if while_waiting:
        with Line(dsn, db, edit) as line:
            sent = line.send(partial(approve, client, shown))
            line.let_go()
            reply = sent.result(timeout=20)
    else:
        db.execute(edit)
        reply = approve(client, shown)

    assert_refused(reply, 409, "CLAIM_CHANGED")
    assert_refused(approve(client, shown, request_hash="0" * 64), 409, "CLAIM_CHANGED")
    assert (approvals(db), states(db)) == ([], ["submitted"])
    approved(client, screen(client, shown))


def test_the_hash_of_another_claim_does_not_approve_this_one(db: Conn, company: Company) -> None:
    client = company.open()
    first, second = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")

    reply = approve(client, first, request_hash=second["request_hash"])

    assert_refused(reply, 409, "CLAIM_CHANGED")
    assert approvals(db) == []


def test_the_first_refusal_that_applies_is_the_answer(db: Conn, company: Company) -> None:
    client = company.open(limits={"asha": 1, "ravi": 1, "meera": AMOUNT})
    claim = submitted(client) | {"request_hash": "0" * 64}
    db.execute("UPDATE claims SET state = 'rejected'")
    before = rows(db, EVERYTHING)

    assert_refused(approve(client, claim, "login-asha"), 403, "APPROVER_IS_CLAIMANT")
    assert_refused(approve(client, claim, "login-ravi"), 403, "ABOVE_LIMIT")
    assert_refused(approve(client, claim, "login-meera"), 409, NOT_AWAITING)
    assert rows(db, EVERYTHING) == before


@at_every_default_isolation_level
@pytest.mark.parametrize("expired", [False, True], ids=["submitted", "approval expired"])
def test_ten_approvals_at_once_give_one_token(
    dsn: str, db: Conn, company: Company, level: str, expired: bool
) -> None:
    client = company.open(dsn=with_options(dsn, default_transaction_isolation=level))
    claim = submitted(client)
    if expired:
        approved(client, claim)
        db.execute(EXPIRE)

    with Line(dsn, db, HOLD_THE_CLAIM) as line:
        logins = ["login-ravi", "login-meera"] * 5
        sent = line.send_all([partial(approve, client, claim, login) for login in logins])
        line.let_go()
        replies = [future.result(timeout=20) for future in sent]

    given = [reply.json()["token"] for reply in replies if reply.status_code == 201]
    for reply in replies:
        if reply.status_code != 201:
            assert_refused(reply, 409, NOT_AWAITING)
    assert len(given) == live_approvals(db) == 1
    assert pay(client, claim, given[0]).status_code == 200


@pytest.mark.parametrize("history", ["expired", "failed, then expired", "no approval at all"])
def test_a_claim_can_be_approved_again_once_its_approval_has_expired(
    db: Conn, provider: Provider, company: Company, history: str
) -> None:
    client = company.open()
    claim = submitted(client)
    old_tokens = []
    if history == "no approval at all":
        db.execute("UPDATE claims SET state = 'approved'")
    if history == "failed, then expired":
        provider.posts = [status(400)]
        old_tokens.append(approved(client, claim))
        assert pay(client, claim, old_tokens[0]).status_code == 402
    if history != "no approval at all":
        old_tokens.append(approved(client, claim))
        assert_refused(approve(client, claim, "login-meera"), 409, NOT_AWAITING)
        db.execute(EXPIRE)

    token = approved(client, claim, "login-meera")

    assert_refused(approve(client, claim), 409, NOT_AWAITING)
    assert (live_approvals(db), states(db)) == (1, ["approved"])
    for old_token in old_tokens:
        assert_refused(pay(client, claim, old_token), 409, SPENT)
    assert_settled(db, pay(client, claim, token), claim, token, "paid")


@pytest.mark.parametrize("state", ["paying", "paid", "rejected"])
def test_only_a_waiting_claim_can_be_approved(db: Conn, company: Company, state: str) -> None:
    client = company.open()
    claim = submitted(client)
    approved(client, claim)
    db.execute(EXPIRE)
    db.execute("UPDATE claims SET state = %s", (state,))
    before = rows(db, EVERYTHING)

    assert_refused(approve(client, claim), 409, NOT_AWAITING)

    assert rows(db, EVERYTHING) == before


@pytest.mark.parametrize(
    "ttl",
    [
        pytest.param(None, id="ten minutes"),
        pytest.param(timedelta(seconds=1), id="shortest"),
        pytest.param(timedelta(seconds=90, milliseconds=1), id="a fraction"),
        pytest.param(timedelta(days=1), id="longest"),
    ],
)
def test_the_token_says_what_was_approved(
    dsn: str, db: Conn, company: Company, ttl: timedelta | None
) -> None:
    settings: dict[str, Any] = {} if ttl is None else {"ttl": ttl}
    client = company.open(dsn=with_options(dsn, timezone="Asia/Kolkata"), **settings)
    claim = submitted(client)

    before = database_clock(db)
    reply = approve(client, claim)
    after = database_clock(db)

    assert reply.status_code == 201
    answer = reply.json()
    assert answer.keys() == {"approval_id", "expires_at", "token"}
    assert re.fullmatch(r"apr-[0-9a-f]{32}", answer["approval_id"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", answer["expires_at"])
    expires = datetime.fromisoformat(answer["expires_at"])
    lifetime = ttl or timedelta(minutes=10)
    assert before + lifetime <= expires < after + lifetime + timedelta(seconds=1)
    assert rows(db, "SELECT expires_at FROM approvals") == [(expires,)]
    just_before = expires - timedelta(seconds=1)
    claims = verify(answer["token"], KEYS, issuer="approvals", audience="payouts", now=just_before)
    assert claims == {
        "iss": "approvals",
        "aud": "payouts",
        "sub": claim["claim_id"],
        "jti": answer["approval_id"],
        "req": claim["request_hash"],
        "apr": "ravi",
        "exp": int(expires.timestamp()),
    }
    [approval] = approvals(db)
    assert approval.approval_id == answer["approval_id"]
    assert approval.claim_id == claim["claim_id"]
    assert (approval.approver, approval.live) == ("ravi", True)


@pytest.mark.parametrize(
    ("fault", "payer"),
    [
        pytest.param("ok", "login-kiran", id="by anybody"),
        pytest.param("ok", "login-asha", id="by the claimant"),
        pytest.param("ok", "login-ravi", id="by the approver"),
        pytest.param("fail_after", "login-kiran", id="error after charging"),
        pytest.param("slow", "login-kiran", id="slow"),
    ],
)
def test_an_approved_claim_is_paid(
    db: Conn, provider: Provider, company: Company, fault: str, payer: str
) -> None:
    client = company.open(read_timeout=0.25)
    claim = submitted(client)
    token = approved(client, claim)
    provider.set_fault(fault)

    reply = pay(client, claim, token, payer, spent_by="meera", payer="meera", state="submitted")

    approval = assert_settled(db, reply, claim, token, "paid")
    assert approval.charge_id == "ch_1"
    assert approval.spent_by == LOGINS[payer]
    assert provider.charges == {approval.approval_id: {"charge_id": "ch_1", **CHARGE}}
    assert provider.bodies == [CHARGE]
    assert screen(client, claim) == claim | {"state": "paid"}


@pytest.mark.parametrize(
    ("level", "hold"),
    [
        pytest.param("read committed", HOLD_THE_CLAIM, id="read committed"),
        pytest.param("repeatable read", HOLD_THE_CLAIM, id="repeatable read"),
        pytest.param("serializable", HOLD_THE_CLAIM, id="serializable"),
        pytest.param("read committed", HOLD_THE_APPROVAL, id="waiting for the approval"),
    ],
)
def test_twenty_payments_with_one_token_charge_once(
    dsn: str,
    db: Conn,
    provider: Provider,
    company: Company,
    level: str,
    hold: LiteralString,
) -> None:
    client = company.open(dsn=with_options(dsn, default_transaction_isolation=level))
    claim = submitted(client)
    token = approved(client, claim)

    with Line(dsn, db, hold) as line:
        sent = line.send_all([partial(pay, client, claim, token)] * 20)
        line.let_go()
        replies = [future.result(timeout=20) for future in sent]

    [paid] = [reply for reply in replies if reply.status_code == 200]
    for reply in replies:
        if reply is not paid:
            assert_refused(reply, 409, SPENT)
    assert_settled(db, paid, claim, token, "paid")
    assert provider.bodies == [CHARGE]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param({"amount_minor": AMOUNT + 1}, id="more"),
        pytest.param({"amount_minor": AMOUNT - 1}, id="less"),
        pytest.param({"payee": "ravi"}, id="payee"),
        pytest.param({"payee": "Asha"}, id="payee in capitals"),
        pytest.param({"currency": "USD"}, id="currency"),
    ],
)
def test_another_amount_payee_or_claim_is_refused(
    db: Conn, provider: Provider, company: Company, change: dict[str, Any]
) -> None:
    client = company.open()
    claim, other = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    token, other_token = approved(client, claim), approved(client, other)
    before = rows(db, EVERYTHING)

    assert_refused(pay(client, claim, token, **change), 403, NO_MATCH)
    assert_refused(pay(client, other, token), 403, NO_MATCH)
    assert_refused(pay(client, claim, other_token), 403, NO_MATCH)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []

    assert pay(client, claim, token).status_code == 200
    assert pay(client, other, other_token).status_code == 200


def test_a_token_is_only_good_for_the_approval_on_record(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim, other = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    good, other_good = claims_of(approved(client, claim)), claims_of(approved(client, other))
    unknown = signed(good | {"jti": "apr-" + "0" * 32})
    of_another_claim = signed(good | {"jti": other_good["jti"]})
    before = rows(db, EVERYTHING)

    assert_refused(pay(client, claim, unknown), 409, SPENT)
    assert_refused(pay(client, claim, of_another_claim), 409, SPENT)
    odd_requests: list[object] = [
        None,
        1,
        True,
        [good["req"]],
        {},
        "",
        "zz",
        "\u00e9",
        good["req"][:-1],
    ]
    for odd in odd_requests:
        assert_refused(pay(client, claim, signed(good | {"req": odd})), 403, NO_MATCH)
    without_request = {name: value for name, value in good.items() if name != "req"}
    assert_refused(pay(client, claim, signed(without_request)), 403, NO_MATCH)
    assert rows(db, EVERYTHING) == before

    db.execute("UPDATE claims SET amount_minor = 4200000")
    changed = screen(client, claim)
    of_another_amount = signed(good | {"req": changed["request_hash"]})
    before = rows(db, EVERYTHING)
    assert_refused(pay(client, changed, of_another_amount), 409, SPENT)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def test_an_expired_approval_is_refused_while_its_token_still_counts(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    db.execute(EXPIRE)
    before = rows(db, EVERYTHING)

    verify(token, KEYS, issuer="approvals", audience="payouts", now=datetime.now(UTC))
    assert_refused(pay(client, claim, token), 409, SPENT)

    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def test_the_given_time_only_decides_about_the_token(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    expires = datetime.fromtimestamp(claims_of(token)["exp"], UTC)
    too_late = company.open(now=lambda: expires + timedelta(seconds=30))
    just_in_time = company.open(now=lambda: expires + timedelta(seconds=29))
    before = rows(db, EVERYTHING)

    assert_refused(pay(too_late, claim, token), 403, "TOKEN_INVALID")
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []

    assert_settled(db, pay(just_in_time, claim, token), claim, token, "paid")
    other = submitted(too_late, key=b"key-2")
    latest = database_clock(db) + timedelta(minutes=10, seconds=2)
    assert datetime.fromisoformat(approve(too_late, other).json()["expires_at"]) < latest


@pytest.mark.parametrize(
    "hold",
    [
        pytest.param(HOLD_THE_CLAIM, id="for the claim"),
        pytest.param(HOLD_THE_APPROVAL, id="for the approval"),
    ],
)
def test_a_payment_that_waited_past_the_expiry_is_refused(
    dsn: str, db: Conn, provider: Provider, company: Company, hold: LiteralString
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    db.execute(EXPIRES_SOON)
    before = rows(db, EVERYTHING)

    with Line(dsn, db, hold) as line:
        sent = line.send(partial(pay, client, claim, token))
        assert not sent.done()
        assert rows(db, STILL_LIVE) == [(1,)], "the payment came too late for this test"
        wait_until_expired(db)
        line.let_go()
        reply = sent.result(timeout=20)

    assert_refused(reply, 409, SPENT)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def test_an_approver_who_waited_past_the_expiry_can_approve(
    dsn: str, db: Conn, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    approved(client, claim)
    db.execute(EXPIRES_SOON)

    with Line(dsn, db, HOLD_THE_CLAIM) as line:
        sent = line.send(partial(approve, client, claim, "login-meera"))
        assert rows(db, STILL_LIVE) == [(1,)], "the approver came too late for this test"
        wait_until_expired(db)
        line.let_go()
        reply = sent.result(timeout=20)

    assert reply.status_code == 201
    assert live_approvals(db) == 1


def test_paying_and_approving_again_around_the_expiry_never_leaves_two_approvals(
    dsn: str, db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    db.execute(PAUSE_AFTER_THE_SPEND)
    db.execute(EXPIRES_SOON)
    provider.posts = [status(400)]

    with Line(dsn, db, HOLD_THE_PAUSE) as line:
        payment = line.send(partial(pay, client, claim, token))
        assert not payment.done()
        wait_until_expired(db)
        approval = line.send(partial(approve, client, claim, "login-meera"))
        line.let_go()
        assert payment.result(timeout=20).status_code == 402
        first = approval.result(timeout=20)

    second = approve(client, claim)
    assert sorted([first.status_code, second.status_code]) == [201, 409]
    assert rows(db, LIVE_FOR_EACH_CLAIM) == [(1,)]


@pytest.mark.parametrize("expired", [False, True], ids=["live", "expired"])
@pytest.mark.parametrize("payer_first", [False, True], ids=["approver first", "payer first"])
def test_a_payer_and_an_approver_who_wait_for_one_claim_do_not_block_each_other(
    dsn: str, db: Conn, company: Company, expired: bool, payer_first: bool
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    if expired:
        db.execute(EXPIRE)

    def paying() -> httpx.Response:
        return pay(client, claim, token)

    def approving() -> httpx.Response:
        return approve(client, claim, "login-meera")

    with Line(dsn, db, HOLD_THE_CLAIM) as line:
        order = [paying, approving] if payer_first else [approving, paying]
        sent = {one: line.send(one) for one in order}
        line.let_go()
        payment, approval = sent[paying].result(timeout=20), sent[approving].result(timeout=20)

    if expired:
        assert_refused(payment, 409, SPENT)
        assert approval.status_code == 201
    else:
        assert payment.status_code == 200
        assert_refused(approval, 409, NOT_AWAITING)


def test_payments_and_approvals_that_race_around_the_expiry_stay_in_order(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    start = threading.Barrier(8, timeout=10)

    def run(work: Callable[[], httpx.Response]) -> httpx.Response:
        start.wait()
        return work()

    with ThreadPoolExecutor(max_workers=8) as pool:
        for n in range(18):
            claim = submitted(client, key=f"key-{n}".encode())
            token = approved(client, claim)
            provider.posts = [status(400)]
            db.execute(
                "UPDATE approvals SET expires_at = clock_timestamp() + %s"
                " WHERE claim_id = %s AND spent_at IS NULL",
                (timedelta(milliseconds=n % 9 * 6), claim["claim_id"]),
            )
            payers = [pool.submit(run, partial(pay, client, claim, token)) for _ in range(4)]
            approvers = [pool.submit(run, partial(approve, client, claim)) for _ in range(4)]
            paid = [future.result(timeout=20).status_code for future in payers]
            agreed = [future.result(timeout=20).status_code for future in approvers]
            assert sorted(paid) in ([402, 409, 409, 409], [409] * 4)
            assert set(agreed) <= {201, 409}
            assert agreed.count(201) <= 1

    assert all(live == 1 for (live,) in rows(db, LIVE_FOR_EACH_CLAIM))
    assert provider.charges == {}


@pytest.mark.parametrize("payer_waits", [False, True], ids=["before", "while waiting"])
def test_a_claim_rejected_after_approval_is_not_paid_and_the_approval_is_unspent(
    dsn: str, db: Conn, provider: Provider, company: Company, payer_waits: bool
) -> None:
    from training.day06.approvals import reject

    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)

    if payer_waits:
        with Line(dsn, db, "UPDATE claims SET state = 'rejected'") as line:
            sent = line.send(partial(pay, client, claim, token))
            line.let_go()
            reply = sent.result(timeout=20)
    else:
        assert reject(db, claim["claim_id"]) is True
        reply = pay(client, claim, token)

    assert_refused(reply, 409, CHANGED_SINCE)
    assert states(db) == ["rejected"]
    [approval] = approvals(db)
    assert (approval.spent, approval.spent_by, approval.live) == (False, None, True)
    assert provider.calls == []


@pytest.mark.parametrize(
    ("state", "rejected"),
    [
        ("submitted", True),
        ("approved", True),
        ("paying", False),
        ("paid", False),
        ("rejected", False),
    ],
)
def test_only_a_waiting_claim_can_be_rejected(
    dsn: str, db: Conn, company: Company, state: str, rejected: bool
) -> None:
    from training.day06.approvals import reject

    client = company.open()
    claim, other = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    db.execute("UPDATE claims SET state = %s WHERE claim_id = %s", (state, claim["claim_id"]))

    with psycopg.connect(dsn) as conn:
        assert reject(conn, claim["claim_id"]) is rejected
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        assert states(db) == ["rejected" if rejected else state, "submitted"]
        assert reject(conn, "clm-" + "0" * 32) is False
        conn.execute("SELECT 1")
        with pytest.raises(RuntimeError):
            reject(conn, other["claim_id"])
    assert states(db)[1] == "submitted"


@pytest.mark.parametrize("while_waiting", [False, True], ids=["before", "while waiting"])
@pytest.mark.parametrize(
    ("edit", "undo"),
    [
        pytest.param(
            "UPDATE claims SET amount_minor = 4200000",
            "UPDATE claims SET amount_minor = 420000",
            id="amount",
        ),
        pytest.param(
            "UPDATE claims SET claimant = 'kiran'",
            "UPDATE claims SET claimant = 'asha'",
            id="payee",
        ),
    ],
)
def test_a_claim_changed_in_the_database_is_not_paid_and_the_approval_is_unspent(
    dsn: str,
    db: Conn,
    provider: Provider,
    company: Company,
    edit: LiteralString,
    undo: LiteralString,
    while_waiting: bool,
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)

    if while_waiting:
        with Line(dsn, db, edit) as line:
            sent = line.send(partial(pay, client, claim, token))
            line.let_go()
            reply = sent.result(timeout=20)
    else:
        db.execute(edit)
        reply = pay(client, claim, token)

    assert_refused(reply, 409, CHANGED_SINCE)
    assert_refused(pay(client, screen(client, claim), token), 403, NO_MATCH)
    assert (states(db), live_approvals(db)) == (["approved"], 1)
    assert provider.calls == []
    db.execute(undo)
    assert_settled(db, pay(client, claim, token), claim, token, "paid")


def test_an_edit_during_the_payment_does_not_change_what_paystub_is_asked(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open(raise_server_exceptions=False)
    claim = submitted(client)
    token = approved(client, claim)
    db.execute(EDIT_RIGHT_AFTER_THE_SPEND)

    pay(client, claim, token)

    assert rows(db, "SELECT amount_minor, claimant FROM claims") == [(4_200_000, "ravi")]
    assert provider.bodies == [CHARGE]


@at_every_default_isolation_level
def test_paying_and_rejecting_at_once_never_does_both(
    dsn: str, db: Conn, provider: Provider, company: Company, level: str
) -> None:
    from training.day06.approvals import reject

    other_default = with_options(dsn, default_transaction_isolation=level)
    client = company.open(dsn=other_default)

    def rejecting(claim: Claim) -> bool:
        with psycopg.connect(other_default) as conn:
            rejected: bool = reject(conn, claim["claim_id"])
            return rejected

    for n in range(4):
        claim = submitted(client, key=f"key-{n}".encode())
        token = approved(client, claim)
        charges = len(provider.charges)
        with Line(dsn, db, HOLD_THE_CLAIM) as line:
            if n % 2:
                payment = line.send(partial(pay, client, claim, token))
            rejection = line.send(partial(rejecting, claim))
            if not n % 2:
                payment = line.send(partial(pay, client, claim, token))
            line.let_go()
            reply, rejected = payment.result(timeout=20), rejection.result(timeout=20)

        assert rejected is (reply.status_code != 200)
        if rejected:
            assert_refused(reply, 409, CHANGED_SINCE)
        assert states(db)[-1] == ("rejected" if rejected else "paid")
        assert approvals(db)[-1].spent is not rejected
        assert len(provider.charges) == charges + (not rejected)


def tokens_that_are_not_ours(token: str) -> dict[str, str]:
    header, payload, signature = token.split(".")
    claims = claims_of(token)
    past = int(datetime.now(UTC).timestamp()) - 60
    public = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared = f"{segment(as_json({'alg': 'HS256', 'kid': KID, 'typ': 'JWT'}))}.{payload}"
    another_approver = segment(as_json(claims | {"apr": "meera"}))
    return {
        "another key": signed(claims, STRANGER),
        "another key id": signed(claims, kid="payouts-4712"),
        "unsigned": f"{segment(as_json({'alg': 'none', 'kid': KID}))}.{payload}.",
        "signature removed": f"{header}.{payload}.",
        "public key as a shared secret": (
            f"{shared}.{segment(hmac.digest(public, shared.encode('ascii'), hashlib.sha256))}"
        ),
        "critical extension": signed(claims, crit=["exp"]),
        "changed payload": f"{header}.{another_approver}.{signature}",
        "changed signature": f"{header}.{payload}.{'B' if signature[0] == 'A' else 'A'}"
        f"{signature[1:]}",
        "another issuer": signed(claims | {"iss": "somebody"}),
        "another audience": signed(claims | {"aud": "refunds"}),
        "expired": signed(claims | {"exp": past}),
        "without expiry": signed({name: claims[name] for name in claims if name != "exp"}),
        "without id": signed({name: claims[name] for name in claims if name != "jti"}),
        "padded": f"{token}=",
        "cut short": token[:-1],
        "with a scheme": f"Bearer {token}",
        "empty": "",
        "odd characters": "\u00e9.\0.\U0001f600",
        "half a character": "\ud800",
        "enormous": "." * 100_000,
        "a login": "login-ravi",
    }


def test_a_token_that_is_not_ours_is_refused_without_a_reason(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    before = rows(db, EVERYTHING)
    forged = tokens_that_are_not_ours(token)

    replies = {name: pay(client, claim, one) for name, one in forged.items()}
    replies["and another amount"] = pay(client, claim, forged["another key"], amount_minor=1)
    nowhere = claim | {"claim_id": "clm-" + "0" * 32}
    replies["and an unknown claim"] = pay(client, nowhere, forged["another key"])

    for reply in replies.values():
        assert_refused(reply, 403, "TOKEN_INVALID")
    assert (
        len({(reply.content, str(sorted(reply.headers.items()))) for reply in replies.values()})
        == 1
    )
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []
    assert pay(client, claim, token).status_code == 200


@pytest.mark.parametrize(
    ("posts", "code"),
    [
        pytest.param([], 200, id="paid"),
        pytest.param([status(400)], 402, id="not paid"),
        pytest.param([status(504)] * 3, 202, id="unknown"),
    ],
)
def test_a_used_token_is_refused_later_too(
    db: Conn, provider: Provider, company: Company, posts: list[ASGIApp], code: int
) -> None:
    client = company.open()
    an_hour_later = company.open(now=lambda: datetime.now(UTC) + timedelta(hours=1))
    claim = submitted(client)
    token = approved(client, claim)
    provider.posts = list(posts)
    assert pay(client, claim, token).status_code == code
    calls = list(provider.calls)
    before = rows(db, EVERYTHING)

    assert_refused(pay(client, claim, token), 409, SPENT)
    assert_refused(pay(client, claim, token, "login-meera"), 409, SPENT)
    assert_refused(pay(an_hour_later, claim, token), 403, "TOKEN_INVALID")
    assert rows(db, EVERYTHING) == before

    db.execute(ONE_HOUR_PASSES)
    before = rows(db, EVERYTHING)
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == calls


def test_paystub_gets_the_approval_id_as_its_key(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    provider.posts = [status(503), status(504)]

    reply = pay(client, claim, token)

    approval = assert_settled(db, reply, claim, token, "paid")
    one_attempt = [("POST", approval.approval_id), ("GET", approval.approval_id)]
    assert provider.calls == [*one_attempt, *one_attempt, ("POST", approval.approval_id)]
    assert provider.bodies == [CHARGE] * 3
    assert provider.charges.keys() == {approval.approval_id}


def test_the_spend_is_committed_before_paystub_is_called(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    seen: list[tuple[str, list[str], Approval]] = []
    provider.during = lambda method: seen.append((method, states(db), approvals(db)[0]))
    provider.posts = [status(503)]

    reply = pay(client, claim, token)

    assert [method for method, _, _ in seen] == ["POST", "GET", "POST"]
    for _, state, approval in seen:
        assert state == ["paying"]
        assert (approval.spent, approval.spent_by) == (True, "kiran")
        assert (approval.outcome, approval.settled) == (None, False)
    assert_settled(db, reply, claim, token, "paid")


def test_no_database_connection_is_open_during_the_payment(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    seen: list[tuple[str, list[TupleRow]]] = []

    def look(method: str) -> None:
        give_up = time.monotonic() + 1
        while (connections := rows(db, CONNECTIONS)) and time.monotonic() < give_up:
            time.sleep(0.01)
        seen.append((method, connections))

    provider.posts = [status(503), status(504)]
    provider.during = look

    reply = pay(client, claim, token)

    assert seen == [("POST", []), ("GET", []), ("POST", []), ("GET", []), ("POST", [])]
    assert_settled(db, reply, claim, token, "paid")


@pytest.mark.parametrize("code", [400, 500, 503])
def test_a_payment_that_failed_needs_a_new_approval(
    db: Conn, provider: Provider, company: Company, code: int
) -> None:
    client = company.open()
    claim = submitted(client)
    token = approved(client, claim)
    provider.posts = [status(code)] * (3 if code == 503 else 1)

    reply = pay(client, claim, token)

    failed = assert_settled(db, reply, claim, token, "not_paid")
    assert provider.charges == {}
    calls = list(provider.calls)
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert provider.calls == calls

    new_token = approved(client, claim, "login-meera")
    assert_refused(pay(client, claim, token), 409, SPENT)
    paid = assert_settled(db, pay(client, claim, new_token), claim, new_token, "paid")
    assert paid.approval_id != failed.approval_id
    assert provider.charges.keys() == {paid.approval_id}
    assert approvals(db)[0] == failed


@pytest.mark.parametrize(
    ("posts", "lookups"),
    [
        pytest.param([silence] * 3, [], id="timeout"),
        pytest.param([broken_connection] * 3, [], id="broken connection"),
        pytest.param([status(504)] * 3, [], id="504"),
        pytest.param([status(400)], [status(500)], id="lookup 500"),
        pytest.param(None, None, id="stopped"),
    ],
)
def test_an_unknown_outcome_leaves_the_claim_paying(
    db: Conn,
    provider: Provider,
    company: Company,
    caplog: pytest.LogCaptureFixture,
    posts: list[ASGIApp] | None,
    lookups: list[ASGIApp] | None,
) -> None:
    from training.day06.approvals import reject

    url = None
    if posts is None or lookups is None:
        with serving(status(500)) as url:
            assert httpx.get(url, timeout=5, trust_env=False).status_code == 500
    else:
        provider.posts, provider.lookups = list(posts), list(lookups)
    client = company.open(read_timeout=0.25, url=url)
    claim = submitted(client)
    token = approved(client, claim)

    reply = pay(client, claim, token)

    approval = assert_settled(db, reply, claim, token, None)
    assert is_logged(caplog, logging.WARNING, approval.approval_id)
    calls = list(provider.calls)
    before = rows(db, EVERYTHING)
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert_refused(approve(client, claim), 409, NOT_AWAITING)
    assert reject(db, claim["claim_id"]) is False
    db.execute(ONE_HOUR_PASSES)
    assert_refused(approve(client, claim), 409, NOT_AWAITING)
    db.execute(ONE_HOUR_PASSES.replace(" - ", " + "))
    assert rows(db, EVERYTHING) == before
    assert provider.calls == calls


PAID_ON_THE_APPROVAL: LiteralString = (
    " BEFORE UPDATE ON approvals FOR EACH ROW WHEN (NEW.outcome = 'paid')"
)
PAID_ON_THE_CLAIM: LiteralString = " BEFORE UPDATE ON claims FOR EACH ROW WHEN (NEW.state = 'paid')"
PAID_AT_THE_COMMIT: LiteralString = (
    " AFTER UPDATE ON claims DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (NEW.state = 'paid')"
)
NOT_PAID_ON_THE_APPROVAL: LiteralString = (
    " BEFORE UPDATE ON approvals FOR EACH ROW WHEN (NEW.outcome = 'not_paid')"
)
NOT_PAID_ON_THE_CLAIM: LiteralString = (
    " BEFORE UPDATE ON claims FOR EACH ROW WHEN (NEW.state = 'submitted')"
)
CREATE: LiteralString = "CREATE TRIGGER broken"
CREATE_DEFERRED: LiteralString = "CREATE CONSTRAINT TRIGGER broken"
FAILS: LiteralString = " EXECUTE FUNCTION fail()"
FINDS_NOTHING: LiteralString = " EXECUTE FUNCTION skip()"


@pytest.mark.parametrize(
    ("posts", "charge_id", "broken"),
    [
        pytest.param([], "ch_1", CREATE + PAID_ON_THE_APPROVAL + FAILS, id="approval"),
        pytest.param([], "ch_1", CREATE + PAID_ON_THE_CLAIM + FAILS, id="claim"),
        pytest.param([], "ch_1", CREATE_DEFERRED + PAID_AT_THE_COMMIT + FAILS, id="commit"),
        pytest.param(
            [], "ch_1", CREATE + PAID_ON_THE_APPROVAL + FINDS_NOTHING, id="no approval found"
        ),
        pytest.param([], "ch_1", CREATE + PAID_ON_THE_CLAIM + FINDS_NOTHING, id="no claim found"),
        pytest.param(
            [status(400)], None, CREATE + NOT_PAID_ON_THE_APPROVAL + FAILS, id="not paid, approval"
        ),
        pytest.param(
            [status(400)], None, CREATE + NOT_PAID_ON_THE_CLAIM + FAILS, id="not paid, claim"
        ),
        pytest.param(
            [status(400)],
            None,
            CREATE + NOT_PAID_ON_THE_CLAIM + FINDS_NOTHING,
            id="not paid, no claim found",
        ),
        pytest.param([status(503)], None, None, id="while paying"),
    ],
)
def test_a_failure_to_record_the_payment_is_logged_and_not_hidden(
    db: Conn,
    provider: Provider,
    company: Company,
    caplog: pytest.LogCaptureFixture,
    posts: list[ASGIApp],
    charge_id: str | None,
    broken: LiteralString | None,
) -> None:
    def no_rest(seconds: float) -> None:
        raise RuntimeError("broken on purpose")

    client = company.open(raise_server_exceptions=False, sleep=no_rest)
    claim = submitted(client)
    token = approved(client, claim)
    provider.posts = list(posts)
    if broken is not None:
        db.execute(FAIL)
        db.execute(SKIP)
        db.execute(broken)

    reply = pay(client, claim, token)

    if broken is not None:
        db.execute("DROP FUNCTION fail(), skip() CASCADE")
    assert reply.status_code == 500
    [approval] = approvals(db)
    assert is_logged(caplog, logging.ERROR, approval.approval_id, charge_id or "")
    assert states(db) == ["paying"]
    assert (approval.spent, approval.spent_by) == (True, "kiran")
    assert (approval.outcome, approval.charge_id, approval.settled) == (None, None, False)
    calls = list(provider.calls)
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert_refused(approve(client, claim), 409, NOT_AWAITING)
    assert provider.calls == calls


def test_the_record_names_who_asked_who_approved_and_who_paid(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open()
    provider.posts = [status(400)]
    moments = [database_clock(db)]

    claim = submitted(client)
    moments.append(database_clock(db))
    for approver, payer in [("login-ravi", "login-kiran"), ("login-meera", "login-asha")]:
        token = approved(client, claim, approver)
        moments.append(database_clock(db))
        pay(client, claim, token, payer)
        moments.append(database_clock(db))
        assert_refused(pay(client, claim, token, "login-ravi"), 409, SPENT)

    [(claimant, submitted_at)] = rows(db, "SELECT claimant, submitted_at FROM claims")
    first, second = rows(
        db,
        "SELECT approver, spent_by, outcome, charge_id, approved_at, spent_at, settled_at"
        " FROM approvals ORDER BY approved_at",
    )
    assert claimant == "asha"
    assert first[:4] == ("ravi", "kiran", "not_paid", None)
    assert second[:4] == ("meera", "asha", "paid", "ch_1")
    started, asked, approved_first, paid_first, approved_second, paid_second = moments
    assert started < submitted_at < asked < first[4] < approved_first
    assert approved_first < first[5] < first[6] < paid_first
    assert paid_first < second[4] < approved_second < second[5] < second[6] < paid_second


def test_the_database_refuses_a_second_payment_of_a_claim(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open(raise_server_exceptions=False)
    claim = submitted(client)
    assert pay(client, claim, approved(client, claim)).status_code == 200
    db.execute("UPDATE claims SET state = 'submitted'")
    second = approved(client, claim)
    calls = list(provider.calls)
    before = rows(db, EVERYTHING)
    spend: LiteralString = """
        UPDATE approvals SET spent_at = clock_timestamp(), spent_by = 'kiran'
        WHERE spent_at IS NULL
    """

    assert pay(client, claim, second).status_code == 500

    assert rows(db, EVERYTHING) == before
    assert provider.calls == calls
    with pytest.raises(errors.UniqueViolation):
        db.execute(spend)
    db.execute(
        "UPDATE approvals SET outcome = NULL, charge_id = NULL, settled_at = NULL"
        " WHERE spent_at IS NOT NULL"
    )
    with pytest.raises(errors.UniqueViolation):
        db.execute(spend)
    db.execute(
        "UPDATE approvals SET outcome = 'not_paid', settled_at = clock_timestamp()"
        " WHERE spent_at IS NOT NULL"
    )
    db.execute(spend)


NEW_CLAIM: LiteralString = """
    INSERT INTO claims (claim_id, claimant, request_key, amount_minor, currency, state)
    VALUES (%(claim_id)s, %(claimant)s, %(request_key)s, %(amount_minor)s, %(currency)s, %(state)s)
"""
NEW_APPROVAL: LiteralString = """
    INSERT INTO approvals (approval_id, claim_id, request_hash, approver, expires_at, spent_at,
                           spent_by, outcome, charge_id, settled_at)
    VALUES ('apr-1', %(claim_id)s, %(request_hash)s, 'ravi', %(expires_at)s, %(spent_at)s,
            %(spent_by)s, %(outcome)s, %(charge_id)s, %(settled_at)s)
"""
MOMENT = datetime(2026, 12, 31, 10, tzinfo=UTC)
A_CLAIM = {
    "claim_id": "clm-1",
    "claimant": "asha",
    "request_key": "key-1",
    "amount_minor": 1,
    "currency": "INR",
    "state": "submitted",
}
A_PAID_APPROVAL = {
    "claim_id": "clm-1",
    "request_hash": bytes(32),
    "expires_at": MOMENT,
    "spent_at": MOMENT - timedelta(microseconds=1),
    "spent_by": "kiran",
    "outcome": "paid",
    "charge_id": "ch_1",
    "settled_at": MOMENT,
}


def test_the_tables_refuse_what_can_never_be_true(db: Conn) -> None:
    for wrong in (
        {"amount_minor": 0},
        {"amount_minor": MAX_AMOUNT + 1},
        {"currency": "USD"},
        {"state": "lost"},
    ):
        with pytest.raises(errors.CheckViolation):
            db.execute(NEW_CLAIM, A_CLAIM | wrong)
    db.execute(NEW_CLAIM, A_CLAIM | {"amount_minor": MAX_AMOUNT})
    with pytest.raises(errors.UniqueViolation):
        db.execute(NEW_CLAIM, A_CLAIM | {"claim_id": "clm-2"})

    for wrong_approval in (
        {"request_hash": bytes(31)},
        {"spent_at": MOMENT},
        {"spent_by": None},
        {"spent_at": None},
        {"spent_at": None, "spent_by": None},
        {"outcome": "refunded", "charge_id": None},
        {"outcome": None, "charge_id": None},
        {"outcome": None, "settled_at": None},
        {"outcome": "not_paid"},
        {"charge_id": None},
        {"settled_at": None},
    ):
        with pytest.raises(errors.CheckViolation):
            db.execute(NEW_APPROVAL, A_PAID_APPROVAL | wrong_approval)
    with pytest.raises(errors.ForeignKeyViolation):
        db.execute(NEW_APPROVAL, A_PAID_APPROVAL | {"claim_id": "clm-2"})
    db.execute(NEW_APPROVAL, A_PAID_APPROVAL)


@pytest.mark.parametrize("level", ["repeatable read", "serializable"])
def test_every_change_is_made_at_read_committed(
    dsn: str, db: Conn, provider: Provider, company: Company, level: str
) -> None:
    from training.day06.approvals import reject

    other_default = with_options(dsn, default_transaction_isolation=level)
    client = company.open(dsn=other_default)
    db.execute(NOTE_THE_ISOLATION)
    provider.posts = [status(400)]

    claim = submitted(client)
    assert pay(client, claim, approved(client, claim)).status_code == 402
    assert pay(client, claim, approved(client, claim)).status_code == 200
    other = submitted(client, key=b"key-2")
    with psycopg.connect(other_default) as conn:
        assert reject(conn, other["claim_id"]) is True

    noted = rows(db, "SELECT state, isolation FROM noted")
    assert {state for state, _ in noted} == {"submitted", "approved", "paying", "paid", "rejected"}
    assert {isolation for _, isolation in noted} == {"read committed"}


def everything_stored(db: Conn) -> str:
    tables = rows(db, "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
    assert {"claims", "approvals"} <= {table for (table,) in tables}
    query = sql.SQL("SELECT stored::text FROM {} stored")
    return "\n".join(
        text for (table,) in tables for (text,) in db.execute(query.format(sql.Identifier(table)))
    )


def everything_logged(caplog: pytest.LogCaptureFixture) -> str:
    formatter = logging.Formatter()
    return "\n".join(
        f"{formatter.format(record)}\n{record.__dict__!r}" for record in caplog.records
    )


def test_a_token_is_never_logged_or_stored(
    db: Conn,
    provider: Provider,
    company: Company,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(1)
    client = company.open(raise_server_exceptions=False)
    claim, other = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    tokens = [approved(client, claim), approved(client, other)]
    provider.posts = [status(400), status(503)]
    replies = [
        pay(client, claim, tokens[0], amount_minor=1),
        pay(client, other, tokens[0]),
        pay(client, claim, tokens[0] + "="),
        pay(client, claim, [tokens[0]]),
        pay(client, claim, tokens[0], amount_minor=None),
        pay(client, claim, tokens[0]),
        pay(client, claim, tokens[0]),
        approve(client, claim, request_hash=tokens[0]),
    ]
    codes = [403, 403, 403, 422, 422, 402, 409, 422]
    assert [reply.status_code for reply in replies] == codes
    tokens.append(approved(client, claim))
    db.execute(FAIL)
    db.execute(CREATE + PAID_ON_THE_CLAIM + FAILS)
    replies.append(pay(client, claim, tokens[2]))
    db.execute("DROP FUNCTION fail() CASCADE")
    assert replies[-1].status_code == 500
    replies.append(pay(client, other, tokens[1]))
    assert replies[-1].status_code == 200
    replies.append(call(client, "GET", f"/claims/{claim['claim_id']}"))
    replies.append(submit(client))

    printed = "".join(capfd.readouterr())
    places = {
        "log": everything_logged(caplog),
        "output": printed,
        "database": everything_stored(db),
        "answers": "\n".join(f"{reply.text}\n{reply.headers}" for reply in replies),
        "PayStub": f"{provider.calls}{provider.bodies}{provider.charges}",
    }
    assert "token refused" in places["log"]
    for token in tokens:
        _, payload, signature = token.split(".")
        for part in (payload, signature):
            pieces = {part[start : start + 16] for start in range(len(part) - 15)}
            pieces |= {piece.encode("ascii").hex() for piece in pieces}
            for place, content in places.items():
                assert not [piece for piece in pieces if piece in content], place


SECRET = "c2VjcmV0"


@pytest.mark.parametrize(
    ("path", "content"),
    [
        pytest.param("", {"amount_minor": SECRET, "currency": "INR"}, id="text as amount"),
        pytest.param("", {"amount_minor": 1, "currency": SECRET}, id="another currency"),
        pytest.param("", {"note": SECRET}, id="nothing of a claim"),
        pytest.param("", [SECRET], id="a list as a claim"),
        pytest.param("/{claim_id}/approval", {"request_hash": SECRET}, id="token as hash"),
        pytest.param("/{claim_id}/approval", {"approval": SECRET}, id="no hash"),
        pytest.param("/{claim_id}/approval", SECRET, id="a text as an approval"),
        pytest.param("/clm-unknown/approval", {"token": SECRET}, id="unknown claim, no hash"),
        pytest.param(
            "/{claim_id}/payment",
            {"payee": "asha", "currency": "INR", "approval": SECRET},
            id="no amount",
        ),
        pytest.param(
            "/{claim_id}/payment",
            {"payee": "asha", "amount_minor": "1", "currency": "INR", "approval": SECRET},
            id="amount as text",
        ),
        pytest.param(
            "/{claim_id}/payment",
            {"payee": "asha", "amount_minor": True, "currency": "INR", "approval": SECRET},
            id="true as amount",
        ),
        pytest.param(
            "/{claim_id}/payment",
            {"payee": "asha", "amount_minor": 1.5, "currency": "INR", "approval": SECRET},
            id="fraction as amount",
        ),
        pytest.param(
            "/{claim_id}/payment",
            {"payee": 1, "amount_minor": 1, "currency": None, "approval": [SECRET]},
            id="token in a list",
        ),
        pytest.param("/{claim_id}/payment", {SECRET: SECRET}, id="token as a field"),
        pytest.param("/{claim_id}/payment", [SECRET], id="a list as a payment"),
        pytest.param("/{claim_id}/payment", b'{"approval": "' + SECRET.encode(), id="no JSON"),
        pytest.param("/{claim_id}/payment", SECRET.encode(), id="only the token"),
    ],
)
def test_a_422_never_quotes_what_was_sent(
    db: Conn,
    provider: Provider,
    company: Company,
    caplog: pytest.LogCaptureFixture,
    path: str,
    content: object,
) -> None:
    caplog.set_level(1)
    client = company.open()
    claim = submitted(client)
    before = rows(db, EVERYTHING)

    reply = call(
        client,
        "POST",
        "/claims" + path.format(claim_id=claim["claim_id"]),
        content if isinstance(content, bytes) else as_json(content),
        key=b"key-2",
    )

    assert reply.status_code == 422
    assert reply.json().keys() == {"detail"}
    assert reply.json()["detail"]
    assert all(error.keys() == {"type", "loc", "msg"} for error in reply.json()["detail"])
    assert SECRET not in reply.text
    assert SECRET not in everything_logged(caplog)
    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def test_odd_claim_ids_and_values_are_refused_and_never_a_500(
    db: Conn, provider: Provider, company: Company
) -> None:
    client = company.open(clients=LOGINS | {"login-asha": "Zo\u00eb"})
    claim = submitted(client)
    token = approved(client, claim)
    claim_id = claim["claim_id"]
    before = rows(db, EVERYTHING)

    odd_ids = ["%00", f"{claim_id}%00", "%FF", "%ED%A0%80", "%F0%9F%98%80", f"{claim_id}%20"]
    odd_ids += [claim_id.upper(), f"{claim_id}%0A", "'%20OR%20''='", "%25", "null", "x" * 5000]
    for odd_id in odd_ids:
        nowhere = claim | {"claim_id": odd_id}
        assert_refused(call(client, "GET", f"/claims/{odd_id}"), 404, "CLAIM_NOT_FOUND")
        assert_refused(approve(client, nowhere), 404, "CLAIM_NOT_FOUND")
        assert_refused(approve(client, nowhere, "login-kiran"), 404, "CLAIM_NOT_FOUND")
        assert_refused(pay(client, nowhere, token), 403, NO_MATCH)
        assert_refused(pay(client, nowhere, "x"), 403, "TOKEN_INVALID")
    with_a_slash = call(client, "GET", f"/claims/{claim_id}%2Fmore")
    assert with_a_slash.status_code == 404

    odd_payees = ["", "Zoe\u0308", "Zo\u00eb ", "Zo\u00eb\0", "\ud800", "\u0378", "x" * 5000]
    for payee in odd_payees:
        assert_refused(pay(client, claim, token, payee=payee), 403, NO_MATCH)
    for amount in (0, -1, -AMOUNT, 2**53, 2**63, 10**30, -(10**30)):
        assert_refused(pay(client, claim, token, amount_minor=amount), 403, NO_MATCH)
    for currency in ("", "inr", "INR ", "\ud800", "\0"):
        assert_refused(pay(client, claim, token, currency=currency), 403, NO_MATCH)
    right_hash = claim["request_hash"]
    odd_hashes = [right_hash.upper(), right_hash[:-1], right_hash + "0", f"{right_hash}\n"]
    odd_hashes += [f" {right_hash[1:]}", "g" * 64, "\uff11" * 64, "", "\ud800" * 64, None, 1]
    for request_hash in odd_hashes:
        reply = approve(client, claim, "login-meera", request_hash=request_hash)
        assert (reply.status_code, reply.json().keys()) == (422, {"detail"})
    for wrong_amount in (0, -1, 2**53, 10**30, 1.5, "1", True, None, [1]):
        assert submit(client, wrong_amount, b"key-2").status_code == 422
    for wrong_currency in ("USD", "inr", "", "\ud800", None, 1):
        assert submit(client, key=b"key-2", currency=wrong_currency).status_code == 422
    enormous = b'{"amount_minor": ' + b"1" * 5000 + b', "currency": "INR"}'
    assert call(client, "POST", "/claims", enormous, key=b"key-2").status_code in (400, 422)

    assert rows(db, EVERYTHING) == before
    assert provider.calls == []
    assert submit(client, key=b"key-2").status_code == 201
    assert pay(client, claim, token).status_code == 200


def test_without_a_login_nothing_happens(db: Conn, provider: Provider, company: Company) -> None:
    client = company.open()
    claim, waiting = submitted(client, key=b"key-1"), submitted(client, key=b"key-2")
    token = approved(client, claim)
    before = rows(db, EVERYTHING)
    payment = {"payee": "asha", "amount_minor": AMOUNT, "currency": "INR", "approval": token}
    requests: list[tuple[str, str, object]] = [
        ("POST", "/claims", {"amount_minor": 1, "currency": "INR"}),
        ("GET", f"/claims/{claim['claim_id']}", None),
        ("GET", "/claims/clm-unknown", None),
        (
            "POST",
            f"/claims/{waiting['claim_id']}/approval",
            {"request_hash": waiting["request_hash"]},
        ),
        ("POST", f"/claims/{waiting['claim_id']}/approval", {}),
        ("POST", f"/claims/{claim['claim_id']}/payment", payment),
        ("POST", f"/claims/{claim['claim_id']}/payment", payment | {"approval": "x"}),
    ]

    for method, path, body in requests:
        content = None if body is None else as_json(body)
        for login in (None, "", "login-nobody", "ravi", "LOGIN-RAVI", token):
            reply = call(client, method, path, content, login, b"key-3")
            assert_refused(reply, 401, "UNAUTHENTICATED")
            assert reply.headers["WWW-Authenticate"] == "Bearer"

    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def refused_name(name: str) -> list[dict[str, Any]]:
    return [{"clients": LOGINS | {"login-new": name}}, {"limits": LIMITS | {name: 1}}]


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({"ttl": timedelta(seconds=1) - timedelta(microseconds=1)}, id="short ttl"),
        pytest.param({"ttl": timedelta(0)}, id="no ttl"),
        pytest.param({"ttl": timedelta(minutes=-10)}, id="negative ttl"),
        pytest.param({"ttl": timedelta(days=1, microseconds=1)}, id="long ttl"),
        pytest.param({"ttl": timedelta.max}, id="endless ttl"),
        pytest.param({"limits": LIMITS | {"ravi": -1}}, id="negative limit"),
        *(
            pytest.param(settings, id=f"{reason} name in {next(iter(settings))}")
            for reason, name in {
                "empty": "",
                "long": "n" * 201,
                "decomposed": "Zoe\u0308",
                "broken": "\ud800",
                "unassigned": "\u0378",
                "NUL in a": "as\0ha",
            }.items()
            for settings in refused_name(name)
        ),
        pytest.param({"timeout": httpx.Timeout(None)}, id="no timeout"),
        pytest.param({"timeout": httpx.Timeout(5, connect=None)}, id="no connect timeout"),
        pytest.param({"timeout": httpx.Timeout(5, read=None)}, id="no read timeout"),
        pytest.param({"timeout": httpx.Timeout(5, write=None)}, id="no write timeout"),
        pytest.param({"timeout": httpx.Timeout(5, pool=None)}, id="no pool timeout"),
        pytest.param({"keys": {}}, id="no keys"),
        pytest.param({"keys": {"payouts-4712": KEY.public_key()}}, id="another key id"),
        pytest.param({"keys": {KID: STRANGER.public_key()}}, id="another public key"),
        pytest.param({"signer": TokenSigner(STRANGER, KID)}, id="another private key"),
    ],
)
def test_invalid_settings_are_refused(
    base_dsn: str, provider: Provider, settings: dict[str, Any]
) -> None:
    with ExitStack[bool | None]() as clients, pytest.raises(ValueError):
        Company(base_dsn, provider.url, clients).open(**settings)


def test_settings_at_their_limits_are_accepted(
    db: Conn, provider: Provider, company: Company
) -> None:
    claimant, approver = "\u00e9" * 200, "\u540d" * 200
    client = company.open(
        clients={"login-asha": claimant, "login-ravi": approver, "login-kiran": "k"},
        limits={approver: MAX_AMOUNT, claimant: 0, "nobody": 5},
        ttl=timedelta(days=1),
        keys=KEYS | {"payouts-4712": STRANGER.public_key()},
    )
    company.open(limits={}, ttl=timedelta(seconds=1))
    claim = submitted(client, MAX_AMOUNT)
    token = approved(client, claim)

    assert_settled(db, pay(client, claim, token), claim, token, "paid")
    assert provider.bodies == [{"amount_minor": MAX_AMOUNT, "currency": "INR"}]
