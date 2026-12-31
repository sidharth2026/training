"""A6.4: a payment that was cut off ends in the truth, and is paid at most once."""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import count
from typing import Any, LiteralString, NamedTuple

import httpx
import psycopg
import pytest
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from psycopg import sql
from psycopg.conninfo import make_conninfo
from starlette.types import ASGIApp

from tests.day03.test_checkout import (
    BLOCKED,
    CONNECTIONS,
    Clock,
    Provider,
    assert_refused,
    broken_connection,
    rows,
    serving,
    silence,
    status,
)
from tests.day04.test_purchases import FAIL, on_the_first_call
from tests.day04.test_reconciler import start
from tests.day04.test_sweeper import own_functions_first, wait_for
from tests.day06.test_approvals import (
    AMOUNT,
    CHARGE,
    EVERYTHING,
    EXPIRE,
    HOLD_THE_PAUSE,
    KEY,
    KEYS,
    KID,
    LIMITS,
    LOGINS,
    ONE_HOUR_PASSES,
    PAUSE_AFTER_THE_SPEND,
    SIGNER,
    SKIP,
    SPENT,
    Claim,
    Company,
    Service,
    approvals,
    approved,
    claims_of,
    hash_of,
    pay,
    states,
    submitted,
)
from training.day02.transactions import Conn
from training.day03.paystub import app as paystub_app
from training.day06.api import create_app
from training.day06.schema import create_tables
from training.day06.settler import (
    AlreadyRunning,
    OpenPayment,
    Report,
    open_longer_than,
    settle,
)

type Hooks = dict[str, list[Callable[..., Any]]]

LIMIT = 8.0
SECOND = timedelta(seconds=1)
MICROSECOND = timedelta(microseconds=1)
HOUR = timedelta(hours=1)
NOW = datetime(2031, 5, 6, 7, 8, 9, 101112, tzinfo=UTC)
NOTHING = Report(paid=0, not_paid=0, still_paying=0)
ONE_PAID = Report(paid=1, not_paid=0, still_paying=0)
ONE_NOT_PAID = Report(paid=0, not_paid=1, still_paying=0)
ONE_STILL_PAYING = Report(paid=0, not_paid=0, still_paying=1)
NO_SUCH_CHARGE = {"detail": "no charge with that key"}
PEOPLE_AND_SECRETS = ("asha", "ravi", "meera", "kiran", "zoe", "login-", "eyJ")

ADD_CLAIM: LiteralString = """
    INSERT INTO claims (claim_id, claimant, request_key, amount_minor, currency, state)
    VALUES (%(claim_id)s, 'asha', %(claim_id)s, %(amount)s, 'INR', 'paying')
"""
ADD_SPENT_APPROVAL: LiteralString = """
    INSERT INTO approvals (approval_id, claim_id, request_hash, approver, approved_at, expires_at,
                           spent_at, spent_by, outcome, settled_at)
    SELECT %(approval_id)s, %(claim_id)s, %(request_hash)s, 'ravi', spent - interval '1 minute',
           spent + interval '9 minutes', spent, 'kiran', %(outcome)s::text,
           CASE WHEN %(outcome)s::text IS NOT NULL THEN spent + interval '5 seconds' END
    FROM (SELECT coalesce(%(now)s, clock_timestamp()) - %(age)s::interval AS spent) AS clock
"""
ADD_AN_APPROVAL_THAT_WAS_NEVER_USED: LiteralString = """
    INSERT INTO approvals (approval_id, claim_id, request_hash, approver, expires_at)
    SELECT 'apr-never-used', claim_id, request_hash, approver, spent_at - interval '1 hour'
    FROM approvals
"""
RECORD: LiteralString = """
    WITH recorded AS (
        UPDATE approvals
        SET outcome = %(outcome)s, charge_id = %(charge_id)s, settled_at = clock_timestamp()
        WHERE approval_id = %(approval_id)s
    )
    UPDATE claims SET state = %(state)s WHERE claim_id = %(claim_id)s
"""
STANDINGS: LiteralString = """
    SELECT a.approval_id, c.state, a.outcome, a.charge_id
    FROM approvals a JOIN claims c USING (claim_id)
"""
EVERYTHING_ABOUT: LiteralString = """
    SELECT c::text, a::text FROM claims c JOIN approvals a USING (claim_id) WHERE claim_id = %s
"""
SESSIONS: LiteralString = """
    SELECT a.state, a.xact_start IS NOT NULL,
           (SELECT count(*) FROM pg_locks l WHERE l.pid = a.pid)
    FROM pg_stat_activity a WHERE a.application_name = current_schema()
"""
RUNNING_SETTLERS: LiteralString = """
    SELECT pid FROM pg_locks
    WHERE locktype = 'advisory' AND granted AND objid = 'approvals'::regclass::oid
    AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
"""
NOTE_CHANGED_OUTCOMES: LiteralString = """
    CREATE TABLE changed_outcomes (approval_id text);
    CREATE FUNCTION note_changed_outcome() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF (NEW.outcome, NEW.charge_id) IS DISTINCT FROM (OLD.outcome, OLD.charge_id) THEN
            INSERT INTO changed_outcomes VALUES (OLD.approval_id);
        END IF;
        RETURN NULL;
    END $$;
    CREATE TRIGGER noted AFTER UPDATE ON approvals FOR EACH ROW
    WHEN (OLD.outcome IS NOT NULL) EXECUTE FUNCTION note_changed_outcome()
"""
PAUSE_IN_THE_RECORD: LiteralString = PAUSE_AFTER_THE_SPEND.replace("spent_at", "outcome")
REFUSE: dict[str, LiteralString] = {
    "the approval": """
        CREATE TRIGGER broken BEFORE UPDATE ON approvals FOR EACH ROW
        WHEN (NEW.claim_id = {}) EXECUTE FUNCTION fail()
    """,
    "the claim": """
        CREATE TRIGGER broken BEFORE UPDATE ON claims FOR EACH ROW
        WHEN (NEW.claim_id = {}) EXECUTE FUNCTION fail()
    """,
    "the commit": """
        CREATE CONSTRAINT TRIGGER broken AFTER UPDATE ON claims DEFERRABLE INITIALLY DEFERRED
        FOR EACH ROW WHEN (NEW.claim_id = {}) EXECUTE FUNCTION fail()
    """,
    "the row, named in the error": """
        ALTER TABLE claims ADD CONSTRAINT stays CHECK (claim_id <> {} OR state = 'paying')
    """,
    "no approval found": """
        CREATE TRIGGER broken BEFORE UPDATE ON approvals FOR EACH ROW
        WHEN (NEW.claim_id = {}) EXECUTE FUNCTION skip()
    """,
    "no claim found": """
        CREATE TRIGGER broken BEFORE UPDATE ON claims FOR EACH ROW
        WHEN (NEW.claim_id = {}) EXECUTE FUNCTION skip()
    """,
}
MEND: LiteralString = """
    DROP FUNCTION fail(), skip() CASCADE;
    ALTER TABLE claims DROP CONSTRAINT IF EXISTS stays
"""

A_PROCESS_THAT_STOPS_ITSELF = """
import json, signal, sys
import httpx

job = json.loads(sys.argv[1])
moments = []

def hook_for(moment):
    def hook(message):
        request = message.request if moment == "response" else message
        moments.append([moment, request.method])
        if moments[-1] == job["stop_at"] and moments.count(job["stop_at"]) == 1:
            signal.raise_signal(signal.SIGSTOP)
    return [hook]

paystub = httpx.Client(
    base_url=job["url"],
    timeout=8,
    trust_env=False,
    verify=False,
    event_hooks={moment: hook_for(moment) for moment in ("request", "response")},
)
"""
PAYER = f"""{A_PROCESS_THAT_STOPS_ITSELF}
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from training.day06.api import create_app
from training.day06.tokens import TokenSigner

key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(job["key"]))
app = create_app(
    job["dsn"],
    job["clients"],
    job["limits"],
    TokenSigner(key, job["kid"]),
    {{job["kid"]: key.public_key()}},
    paystub,
    sleep=lambda seconds: None,
)
reply = TestClient(app, raise_server_exceptions=False).post(
    job["path"], json=job["body"], headers={{"Authorization": "Bearer login-kiran"}}
)
print(json.dumps([reply.status_code, reply.text]))
"""
SETTLER = f"""{A_PROCESS_THAT_STOPS_ITSELF}
from training.day06.settler import settle

settle(job["dsn"], paystub, sleep=lambda seconds: None)
"""


class Payment(NamedTuple):
    claim_id: str
    approval_id: str


class Standing(NamedTuple):
    claim: str
    outcome: str | None
    charge_id: str | None


PAYING = Standing("paying", None, None)
FAILED = Standing("submitted", "not_paid", None)


def no_rest(seconds: float) -> None:
    pass


class Office(Company):
    def settle(
        self,
        *,
        dsn: str | None = None,
        url: str | None = None,
        read_timeout: float = 8,
        hooks: Hooks | None = None,
        limit: float = LIMIT,
        sleep: Callable[[float], None] = no_rest,
        **settings: Any,
    ) -> Report:
        paystub = self.paystub(httpx.Timeout(8, read=read_timeout), url)
        paystub.event_hooks = hooks or {}
        run = partial(settle, dsn or self.dsn, paystub, sleep=sleep, **settings)
        return start(run).result(limit)

    def interrupted_service(self, hooks: Hooks) -> Service:
        paystub = self.paystub(httpx.Timeout(8))
        paystub.event_hooks = hooks
        app = create_app(self.dsn, LOGINS, LIMITS, SIGNER, KEYS, paystub, sleep=no_rest)
        return Service(app, False)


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
def office(dsn: str, provider: Provider) -> Iterator[Office]:
    with ExitStack() as clients:
        yield Office(dsn, provider.url, clients)


@pytest.fixture
def other_dsn(base_dsn: str) -> Iterator[str]:
    schema = f"test_{uuid.uuid4().hex[:12]}"
    name = sql.Identifier(schema)
    scoped = make_conninfo(
        base_dsn,
        application_name=schema,
        options=f"-c search_path={schema} -c statement_timeout=10s",
    )
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            with psycopg.connect(scoped, autocommit=True) as conn:
                create_tables(conn)
            yield scoped
        finally:
            admin.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                " WHERE application_name = %s",
                (schema,),
            )
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


@pytest.fixture(autouse=True)
def nobody_is_named_in_the_log(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    caplog.set_level(1)
    yield
    formatter = logging.Formatter()
    for record in caplog.get_records("call"):
        logged = f"{formatter.format(record)}\n{record.__dict__!r}"
        assert not [secret for secret in PEOPLE_AND_SECRETS if secret in logged], logged


@pytest.fixture(autouse=True)
def no_outcome_on_record_is_ever_changed(db: Conn) -> Iterator[None]:
    db.execute(NOTE_CHANGED_OUTCOMES)
    yield
    assert rows(db, "SELECT approval_id FROM changed_outcomes") == []


def add_spent_approval(
    db: Conn,
    claim_id: str,
    age: timedelta,
    *,
    amount: int = AMOUNT,
    outcome: str | None = None,
    approval_id: str | None = None,
    now: datetime | None = None,
) -> str:
    approval_id = approval_id or f"apr-{uuid.uuid4().hex}"
    values = {
        "approval_id": approval_id,
        "claim_id": claim_id,
        "request_hash": bytes.fromhex(hash_of(claim_id, "asha", amount)),
        "outcome": outcome,
        "age": age,
        "now": now,
    }
    db.execute(ADD_SPENT_APPROVAL, values)
    return approval_id


def cut_off(
    db: Conn,
    age: timedelta = HOUR,
    *,
    amount: int = AMOUNT,
    approval_id: str | None = None,
    now: datetime | None = None,
) -> Payment:
    claim_id = f"clm-{uuid.uuid4().hex}"
    db.execute(ADD_CLAIM, {"claim_id": claim_id, "amount": amount})
    return Payment(
        claim_id,
        add_spent_approval(db, claim_id, age, amount=amount, approval_id=approval_id, now=now),
    )


def failed_before(db: Conn, claim_id: str, times: int = 1) -> list[str]:
    ages = [(9 - n) * HOUR for n in range(times)]
    return [add_spent_approval(db, claim_id, age, outcome="not_paid") for age in ages]


def charge(
    provider: Provider, approval_id: str, amount: int = AMOUNT, currency: str = "INR"
) -> str:
    charge_id = f"ch_late_{len(provider.charges) + 1}"
    provider.charges[approval_id] = {
        "charge_id": charge_id,
        "amount_minor": amount,
        "currency": currency,
    }
    return charge_id


def put_on_record(
    db: Conn, payment: Payment, state: str, outcome: str, charge_id: str | None
) -> None:
    values = {"state": state, "outcome": outcome, "charge_id": charge_id} | payment._asdict()
    db.execute(RECORD, values)


def standings(db: Conn) -> dict[str, Standing]:
    return {approval_id: Standing(*rest) for approval_id, *rest in rows(db, STANDINGS)}


def standing(db: Conn, payment: Payment) -> Standing:
    return standings(db)[payment.approval_id]


def everything_about(db: Conn, payment: Payment) -> list[tuple[Any, ...]]:
    return db.execute(EVERYTHING_ABOUT, (payment.claim_id,)).fetchall()


def set_the_clock_of_the_database(db: Conn, moment: datetime) -> None:
    for name in ("clock_timestamp", "now"):
        db.execute(
            sql.SQL("CREATE FUNCTION {}() RETURNS timestamptz LANGUAGE sql AS {}").format(
                sql.Identifier(name), sql.Literal(f"SELECT timestamptz '{moment.isoformat()}'")
            )
        )


def lines(caplog: pytest.LogCaptureFixture, level: int, *parts: str) -> list[str]:
    messages = [record.getMessage() for record in caplog.records if record.levelno == level]
    return [message for message in messages if all(part in message for part in parts)]


def complaints(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and record.name.startswith("training")
    ]


def at(moment: str, method: str, action: Callable[[], object], nth: int = 1) -> Hooks:
    seen = count(1)

    def hook(message: httpx.Request | httpx.Response) -> None:
        request = message.request if isinstance(message, httpx.Response) else message
        if request.method == method and next(seen) == nth:
            action()

    return {moment: [hook]}


def give(provider: Provider, answers: dict[str, ASGIApp]) -> None:
    def prepare(method: str) -> None:
        _, key = provider.calls[-1]
        if method == "GET" and key in answers:
            provider.lookups.insert(0, answers[key])

    provider.during = prepare


def assert_answer(
    reply: httpx.Response,
    payment: Payment,
    status_code: int,
    state: str,
    charge_id: str | None = None,
) -> None:
    assert reply.status_code == status_code
    assert reply.json() == {
        "claim_id": payment.claim_id,
        "approval_id": payment.approval_id,
        "state": state,
        "charge_id": charge_id,
    }


def payment_with(token: str) -> Payment:
    claims = claims_of(token)
    return Payment(claims["sub"], claims["jti"])


@contextmanager
def process(
    script: str, office: Office, stop_at: tuple[str, str] | None, **job: object
) -> Iterator[subprocess.Popen[str]]:
    job |= {"dsn": office.dsn, "url": office.url, "stop_at": stop_at}
    command = [sys.executable, "-W", "ignore", "-c", script, json.dumps(job)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as started:
        try:
            yield started
        finally:
            started.kill()


def payer(
    office: Office, claim: Claim, token: str, stop_at: tuple[str, str] | None = None
) -> AbstractContextManager[subprocess.Popen[str]]:
    body = {name: claim[name] for name in ("amount_minor", "currency")}
    return process(
        PAYER,
        office,
        stop_at,
        clients=LOGINS,
        limits=LIMITS,
        key=KEY.private_bytes_raw().hex(),
        kid=KID,
        path=f"/claims/{claim['claim_id']}/payment",
        body=body | {"payee": claim["claimant"], "approval": token},
    )


def wait_until_frozen(running: subprocess.Popen[str]) -> None:
    how = os.WSTOPPED | os.WNOHANG | os.WNOWAIT

    def look() -> object:
        assert running.poll() is None, "the process ended before it came to that point"
        return os.waitid(os.P_PID, running.pid, how)

    wait_for(look, "the process at that point")


def wait_until_paused(db: Conn, running: subprocess.Popen[str]) -> None:
    def look() -> bool | None:
        assert running.poll() is None, "the process ended before it came to that point"
        return True if rows(db, BLOCKED) == [(1,)] else None

    wait_for(look, "the process at that point")


def kill(running: subprocess.Popen[str]) -> None:
    running.send_signal(signal.SIGKILL)
    assert running.wait(timeout=LIMIT) == -signal.SIGKILL


def wait_until_nobody_is_connected(db: Conn) -> None:
    wait_for(lambda: True if rows(db, CONNECTIONS) == [] else None, "the end of the sessions")


def wait_until_no_settler_runs(db: Conn) -> None:
    wait_for(lambda: True if rows(db, RUNNING_SETTLERS) == [] else None, "the end of the lock")


def end_the_settlers_session(db: Conn) -> None:
    [(pid,)] = rows(db, RUNNING_SETTLERS)
    db.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))


def test_killed_after_the_spend_and_before_the_payment_the_claim_is_paid_once(
    db: Conn, provider: Provider, office: Office
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)

    with payer(office, claim, token, ("request", "POST")) as running:
        wait_until_frozen(running)
        kill(running)

    [approval] = approvals(db)
    assert (approval.approval_id, approval.claim_id) == (payment.approval_id, payment.claim_id)
    assert (approval.spent, approval.spent_by, approval.outcome) == (True, "kiran", None)
    assert states(db) == ["paying"]
    assert (provider.calls, provider.bodies, provider.charges) == ([], [], {})
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert provider.calls == []

    db.execute(ONE_HOUR_PASSES)
    assert office.settle() == ONE_PAID

    assert provider.charges == {payment.approval_id: {"charge_id": "ch_1", **CHARGE}}
    assert provider.calls == [("GET", payment.approval_id), ("POST", payment.approval_id)]
    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_1")}
    assert approvals(db) == [
        approval._replace(outcome="paid", charge_id="ch_1", settled=True),
    ]
    assert_refused(pay(client, claim, token), 409, SPENT)
    assert office.settle() == NOTHING
    assert len(provider.calls) == 2


@pytest.mark.parametrize("point", ["the answer has arrived", "the record is not committed"])
def test_killed_after_the_payment_and_before_the_record_the_claim_is_paid_once(
    dsn: str, db: Conn, provider: Provider, office: Office, point: str
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)

    if point == "the answer has arrived":
        with payer(office, claim, token, ("response", "POST")) as running:
            wait_until_frozen(running)
            kill(running)
    else:
        db.execute(PAUSE_IN_THE_RECORD)
        with psycopg.connect(dsn, application_name="gate") as gate:
            gate.execute(HOLD_THE_PAUSE)
            with payer(office, claim, token) as running:
                wait_until_paused(db, running)
                kill(running)
        wait_until_nobody_is_connected(db)

    assert standings(db) == {payment.approval_id: PAYING}
    assert provider.charges == {payment.approval_id: {"charge_id": "ch_1", **CHARGE}}
    assert provider.calls == [("POST", payment.approval_id)]

    db.execute(ONE_HOUR_PASSES)
    assert office.settle() == ONE_PAID

    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_1")}
    assert provider.calls == [("POST", payment.approval_id), ("GET", payment.approval_id)]
    assert len(provider.charges) == 1
    assert_refused(pay(client, claim, token), 409, SPENT)


def test_killed_before_the_spend_is_committed_the_approval_still_works(
    dsn: str, db: Conn, provider: Provider, office: Office
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)
    before = rows(db, EVERYTHING)
    db.execute(PAUSE_AFTER_THE_SPEND)

    with psycopg.connect(dsn, application_name="gate") as gate:
        gate.execute(HOLD_THE_PAUSE)
        with payer(office, claim, token) as running:
            wait_until_paused(db, running)
            kill(running)
    wait_until_nobody_is_connected(db)

    assert rows(db, EVERYTHING) == before
    assert states(db) == ["approved"]
    assert office.settle(after=timedelta(0)) == NOTHING
    assert provider.calls == []
    assert_answer(pay(client, claim, token), payment, 200, "paid", "ch_1")
    assert provider.calls == [("POST", payment.approval_id)]


@pytest.mark.parametrize(
    ("stop_at", "charged"),
    [
        pytest.param(("request", "GET"), False, id="before the question"),
        pytest.param(("response", "GET"), False, id="after the question"),
        pytest.param(("request", "POST"), False, id="before the payment"),
        pytest.param(("response", "POST"), True, id="after the payment"),
        pytest.param(None, True, id="in the record"),
    ],
)
def test_a_settler_that_is_killed_can_be_run_again(
    dsn: str,
    db: Conn,
    provider: Provider,
    office: Office,
    stop_at: tuple[str, str] | None,
    charged: bool,
) -> None:
    first, second = cut_off(db, 2 * HOUR), cut_off(db)

    db.execute(PAUSE_IN_THE_RECORD)
    with psycopg.connect(dsn, application_name="gate") as gate:
        gate.execute(HOLD_THE_PAUSE)
        with process(SETTLER, office, stop_at) as running:
            if stop_at is None:
                wait_until_paused(db, running)
            else:
                wait_until_frozen(running)
            kill(running)
    wait_until_nobody_is_connected(db)

    assert standings(db) == {first.approval_id: PAYING, second.approval_id: PAYING}
    assert provider.charges.keys() == ({first.approval_id} if charged else set())
    assert office.settle() == Report(paid=2, not_paid=0, still_paying=0)
    assert provider.charges.keys() == {first.approval_id, second.approval_id}
    assert provider.bodies == [CHARGE] * 2
    assert standings(db) == {
        first.approval_id: Standing("paid", "paid", "ch_1"),
        second.approval_id: Standing("paid", "paid", "ch_2"),
    }


@pytest.mark.parametrize("who", ["the service", "the settler"])
def test_fail_after_ends_as_paid_with_one_charge(
    db: Conn, provider: Provider, office: Office, who: str
) -> None:
    provider.set_fault("fail_after")
    if who == "the service":
        client = office.open()
        claim = submitted(client)
        token = approved(client, claim)
        payment = payment_with(token)
        assert_answer(pay(client, claim, token), payment, 200, "paid", "ch_1")
        db.execute(ONE_HOUR_PASSES)
        assert office.settle() == NOTHING
    else:
        payment = cut_off(db)
        assert office.settle() == ONE_PAID

    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_1")}
    assert provider.charges == {payment.approval_id: {"charge_id": "ch_1", **CHARGE}}
    assert provider.bodies == [CHARGE]


def test_with_paystub_stopped_the_claim_stays_paying_and_is_settled_later(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture
) -> None:
    with serving(status(500)) as stopped:
        assert httpx.get(stopped, timeout=5, trust_env=False).status_code == 500
    client = office.open(url=stopped)
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)

    assert_answer(pay(client, claim, token), payment, 202, "paying")
    db.execute(ONE_HOUR_PASSES)
    before = rows(db, EVERYTHING)
    assert lines(caplog, logging.WARNING, payment.approval_id)
    warned = len(lines(caplog, logging.WARNING, payment.approval_id, "ConnectError"))
    for _ in range(2):
        assert office.settle(url=stopped) == ONE_STILL_PAYING
    assert rows(db, EVERYTHING) == before
    named = lines(caplog, logging.WARNING, payment.approval_id, "ConnectError")
    assert len(named) >= warned + 2

    assert office.settle() == ONE_PAID
    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_1")}
    assert provider.charges.keys() == {payment.approval_id}


@pytest.mark.parametrize("failures", [0, 2], ids=["at once", "after two failures"])
def test_a_charge_that_is_found_is_recorded_and_nothing_is_charged(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture, failures: int
) -> None:
    payment = cut_off(db)
    failed_before(db, payment.claim_id, failures)
    charge_id = charge(provider, payment.approval_id)
    [spent_at] = db.execute(
        "SELECT spent_at FROM approvals WHERE approval_id = %s", (payment.approval_id,)
    ).fetchall()
    [(started,)] = rows(db, "SELECT clock_timestamp()")

    assert office.settle() == ONE_PAID

    assert provider.calls == [("GET", payment.approval_id)]
    assert standing(db, payment) == Standing("paid", "paid", charge_id)
    [(settled_at, ended, *unchanged)] = db.execute(
        "SELECT settled_at, clock_timestamp(), spent_at, spent_by, approver FROM approvals"
        " WHERE approval_id = %s",
        (payment.approval_id,),
    ).fetchall()
    assert started < settled_at < ended
    assert unchanged == [*spent_at, "kiran", "ravi"]
    assert complaints(caplog) == []


def test_without_a_charge_it_pays_with_the_same_key(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture
) -> None:
    payment = cut_off(db, amount=77_700)
    db.execute(ADD_AN_APPROVAL_THAT_WAS_NEVER_USED)
    failed = failed_before(db, payment.claim_id, 2)
    provider.posts = [status(503), status(504)]

    assert office.settle() == ONE_PAID

    questions = [("GET", payment.approval_id), *(("GET", other) for other in failed)]
    one_attempt = [("POST", payment.approval_id), ("GET", payment.approval_id)]
    assert provider.calls[0] == questions[0]
    assert sorted(provider.calls[:3]) == sorted(questions)
    assert provider.calls[3:] == [*one_attempt, *one_attempt, ("POST", payment.approval_id)]
    assert provider.bodies == [{"amount_minor": 77_700, "currency": "INR"}] * 3
    assert standing(db, payment) == Standing("paid", "paid", "ch_1")
    assert complaints(caplog) == []


@pytest.mark.parametrize("code", [400, 500, 503])
def test_a_payment_that_fails_again_needs_a_new_approval(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture, code: int
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    first = payment_with(token)
    provider.posts = [status(504)] * 3
    assert_answer(pay(client, claim, token), first, 202, "paying")
    db.execute(ONE_HOUR_PASSES)
    provider.calls.clear()
    provider.posts = [status(code)] * (3 if code == 503 else 1)
    warned = complaints(caplog)

    assert office.settle() == ONE_NOT_PAID

    assert standings(db) == {first.approval_id: FAILED}
    assert {key for _, key in provider.calls} == {first.approval_id}
    assert provider.charges == {}
    assert complaints(caplog) == warned
    assert office.settle() == NOTHING
    assert_refused(pay(client, claim, token), 409, SPENT)
    never_used = payment_with(approved(client, claim))
    db.execute(EXPIRE)
    new_token = approved(client, claim, "login-meera")
    second = payment_with(new_token)
    provider.calls.clear()
    assert_answer(pay(client, claim, new_token), second, 200, "paid", "ch_1")
    assert provider.calls == [("GET", first.approval_id), ("POST", second.approval_id)]
    assert provider.charges.keys() == {second.approval_id}
    assert standings(db) == {
        first.approval_id: Standing("paid", "not_paid", None),
        never_used.approval_id: Standing("paid", None, None),
        second.approval_id: Standing("paid", "paid", "ch_1"),
    }


@pytest.mark.parametrize(
    ("answer", "named"),
    [
        pytest.param(silence, "ReadTimeout", id="no answer"),
        pytest.param(broken_connection, "RemoteProtocolError", id="broken connection"),
        pytest.param(status(500), "500", id="500"),
        pytest.param(status(503), "503", id="503"),
        pytest.param(JSONResponse(NO_SUCH_CHARGE, status_code=410), "410", id="410"),
        pytest.param(JSONResponse(NO_SUCH_CHARGE), "200", id="no charge, but 200"),
        pytest.param(JSONResponse({"charge_id": "ch_1", **CHARGE}, 202), "202", id="only 202"),
        pytest.param(JSONResponse(CHARGE), "200", id="no charge id"),
        pytest.param(HTMLResponse("<p>ok</p>"), "200", id="not JSON"),
        pytest.param(RedirectResponse("/elsewhere", status_code=302), "302", id="redirect"),
    ],
)
def test_silence_and_errors_leave_the_claim_paying(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    answer: ASGIApp,
    named: str,
) -> None:
    payment = cut_off(db)
    before = rows(db, EVERYTHING)
    provider.lookups = [answer]

    assert office.settle(read_timeout=0.25) == ONE_STILL_PAYING

    assert rows(db, EVERYTHING) == before
    assert provider.calls == [("GET", payment.approval_id)]
    assert lines(caplog, logging.WARNING, payment.approval_id, named)
    assert lines(caplog, logging.ERROR) == []


@pytest.mark.parametrize(
    ("posts", "lookups"),
    [
        pytest.param([silence] * 3, [], id="no answer"),
        pytest.param([status(504)] * 3, [], id="504"),
        pytest.param([status(400)], [paystub_app, status(500)], id="lookup 500"),
    ],
)
def test_a_payment_of_the_settler_without_a_clear_answer_leaves_the_claim_paying(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    posts: list[ASGIApp],
    lookups: list[ASGIApp],
) -> None:
    payment = cut_off(db)
    before = rows(db, EVERYTHING)
    provider.posts, provider.lookups = list(posts), list(lookups)

    assert office.settle(read_timeout=0.25) == ONE_STILL_PAYING

    assert rows(db, EVERYTHING) == before
    assert provider.bodies == [CHARGE] * len(posts)
    assert lines(caplog, logging.WARNING, payment.approval_id)
    assert lines(caplog, logging.ERROR) == []
    assert office.settle() == ONE_PAID
    assert provider.charges.keys() == {payment.approval_id}


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(JSONResponse({"detail": "Not Found"}, 404), id="other detail"),
        pytest.param(JSONResponse(None, 404), id="null"),
        pytest.param(JSONResponse(["detail"], 404), id="a list"),
        pytest.param(JSONResponse("no charge with that key", 404), id="only the text"),
        pytest.param(JSONResponse({"error": NO_SUCH_CHARGE}, 404), id="deeper down"),
        pytest.param(HTMLResponse("no charge with that key", 404), id="HTML"),
        pytest.param(Response(status_code=404), id="no body"),
        pytest.param(Response(b"\xff\xfe\x00", 404), id="not text"),
        pytest.param(None, id="another address"),
    ],
)
def test_the_404_of_another_server_proves_nothing(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    answer: ASGIApp | None,
) -> None:
    payment = cut_off(db)
    charge_id = charge(provider, payment.approval_id)
    before = rows(db, EVERYTHING)
    if answer is not None:
        provider.lookups = [answer]

    url = provider.url if answer is not None else f"{provider.url}/v2"
    assert office.settle(url=url) == ONE_STILL_PAYING

    assert rows(db, EVERYTHING) == before
    assert [method for method, _ in provider.calls] == ["GET"]
    assert lines(caplog, logging.WARNING, payment.approval_id, "404")
    assert office.settle() == ONE_PAID
    assert standing(db, payment) == Standing("paid", "paid", charge_id)


@pytest.mark.parametrize(
    ("after", "age", "is_looked_at"),
    [
        pytest.param(None, 60 * SECOND - MICROSECOND, False, id="just before"),
        pytest.param(None, 60 * SECOND, False, id="exactly then"),
        pytest.param(None, 60 * SECOND + MICROSECOND, True, id="just after"),
        pytest.param(300 * SECOND, 300 * SECOND, False, id="exactly a longer time"),
        pytest.param(300 * SECOND, 301 * SECOND, True, id="after a longer time"),
        pytest.param(13 * SECOND, 14 * SECOND, True, id="after a shorter time"),
        pytest.param(timedelta(0), timedelta(0), False, id="at once"),
        pytest.param(timedelta(0), MICROSECOND, True, id="after no time"),
    ],
)
def test_a_payment_that_may_still_be_running_is_left_alone(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    after: timedelta | None,
    age: timedelta,
    is_looked_at: bool,
) -> None:
    payment = cut_off(db, age, now=NOW)
    set_the_clock_of_the_database(db, NOW)
    charge_id = charge(provider, payment.approval_id)
    settings: dict[str, Any] = {} if after is None else {"after": after}

    report = office.settle(dsn=own_functions_first(office.dsn), **settings)

    if is_looked_at:
        assert report == ONE_PAID
        assert standing(db, payment) == Standing("paid", "paid", charge_id)
    else:
        assert report == NOTHING
        assert provider.calls == []
        assert standing(db, payment) == PAYING
        assert complaints(caplog) == []


def test_the_payment_that_was_spent_first_is_looked_at_first(
    db: Conn, provider: Provider, office: Office
) -> None:
    ages = {"apr-c": 3, "apr-b": 2, "apr-d": 2, "apr-e": 1, "apr-a": 1}
    for approval_id, hours in ages.items():
        cut_off(db, hours * HOUR, approval_id=approval_id, now=NOW)

    assert office.settle(after=timedelta(0), dsn=clock_at(db, office.dsn, NOW)).paid == 5

    asked = [key for method, key in provider.calls if method == "GET"]
    assert asked == ["apr-c", "apr-b", "apr-d", "apr-a", "apr-e"]


def clock_at(db: Conn, dsn: str, moment: datetime) -> str:
    set_the_clock_of_the_database(db, moment)
    return own_functions_first(dsn)


@pytest.mark.parametrize("charged", [True, False], ids=["charged", "not charged"])
@pytest.mark.parametrize(
    "edit",
    [
        pytest.param("amount_minor = 4200000", id="amount"),
        pytest.param("claimant = 'zoe'", id="payee"),
        pytest.param("claimant = U&'zoe\\0308'", id="a payee without canonical form"),
        pytest.param("state = 'submitted'", id="submitted"),
        pytest.param("state = 'approved'", id="approved"),
        pytest.param("state = 'rejected'", id="rejected"),
        pytest.param("state = 'paid'", id="paid"),
    ],
)
def test_a_claim_that_is_not_what_was_approved_is_never_paid(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    edit: LiteralString,
    charged: bool,
) -> None:
    edited, untouched = cut_off(db, 2 * HOUR), cut_off(db)
    if charged:
        charge(provider, edited.approval_id)
    db.execute(
        sql.SQL("UPDATE claims SET {} WHERE claim_id = %s").format(sql.SQL(edit)),
        (edited.claim_id,),
    )
    before = everything_about(db, edited)

    assert office.settle() == Report(paid=1, not_paid=0, still_paying=1)

    assert everything_about(db, edited) == before
    assert {key for _, key in provider.calls} == {untouched.approval_id}
    assert lines(caplog, logging.ERROR, edited.approval_id)
    assert not [line for line in complaints(caplog) if untouched.approval_id in line]


@pytest.mark.parametrize(
    ("amount", "currency"),
    [
        pytest.param(AMOUNT - 1, "INR", id="less"),
        pytest.param(AMOUNT + 1, "INR", id="more"),
        pytest.param(AMOUNT, "USD", id="another currency"),
    ],
)
def test_a_charge_for_another_amount_is_not_recorded(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    amount: int,
    currency: str,
) -> None:
    payment = cut_off(db)
    charge_id = charge(provider, payment.approval_id, amount, currency)
    before = rows(db, EVERYTHING)

    for runs in (1, 2):
        assert office.settle() == ONE_STILL_PAYING
        assert rows(db, EVERYTHING) == before
        assert provider.calls == [("GET", payment.approval_id)] * runs
        assert len(lines(caplog, logging.ERROR, payment.approval_id, charge_id)) >= runs


def test_a_second_settler_does_nothing_while_one_is_running(
    db: Conn, provider: Provider, office: Office, other_dsn: str
) -> None:
    payment = cut_off(db)
    with psycopg.connect(other_dsn, autocommit=True) as other_db:
        elsewhere = cut_off(other_db)
    arrived, go_on = threading.Event(), threading.Event()

    def hold_the_answer() -> None:
        arrived.set()
        go_on.wait(timeout=LIMIT)

    provider.during = on_the_first_call(hold_the_answer)
    first = start(office.settle)
    try:
        assert arrived.wait(timeout=LIMIT), "PayStub was not asked"
        with pytest.raises(AlreadyRunning):
            office.settle(limit=1.5)
        assert provider.calls == [("GET", payment.approval_id)]
        assert office.settle(dsn=other_dsn) == ONE_PAID
        assert provider.charges.keys() == {elsewhere.approval_id}
    finally:
        go_on.set()

    assert first.result(LIMIT) == ONE_PAID
    assert office.settle() == NOTHING
    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_2")}
    assert provider.bodies == [CHARGE] * 2


def test_the_number_of_the_lock_is_the_oid_of_the_table(
    dsn: str, db: Conn, provider: Provider, office: Office
) -> None:
    cut_off(db)

    with psycopg.connect(dsn, autocommit=True) as somebody:
        somebody.execute("SELECT pg_advisory_lock('approvals'::regclass::oid::bigint)")
        with pytest.raises(AlreadyRunning):
            office.settle(limit=1.5)
        assert provider.calls == []
        somebody.execute("SELECT pg_advisory_unlock_all()")
        assert office.settle() == ONE_PAID


def test_a_settler_that_died_does_not_block_the_next_one(
    db: Conn, provider: Provider, office: Office
) -> None:
    payment = cut_off(db)

    with process(SETTLER, office, ("request", "POST")) as running:
        wait_until_frozen(running)
        with pytest.raises(AlreadyRunning):
            office.settle(limit=1.5)
        assert provider.calls == [("GET", payment.approval_id)]
        kill(running)
    wait_until_no_settler_runs(db)

    assert office.settle() == ONE_PAID
    assert provider.charges.keys() == {payment.approval_id}
    assert provider.bodies == [CHARGE]


def test_running_it_again_changes_nothing(db: Conn, provider: Provider, office: Office) -> None:
    ages = [5 * HOUR, 4 * HOUR, 3 * HOUR, 2 * HOUR]
    found, made, refused, edited = (cut_off(db, age) for age in ages)
    charge_id = charge(provider, found.approval_id)
    provider.posts = [paystub_app, status(400)]
    db.execute("UPDATE claims SET claimant = 'zoe' WHERE claim_id = %s", (edited.claim_id,))

    assert office.settle() == Report(paid=2, not_paid=1, still_paying=1)

    assert standings(db) == {
        found.approval_id: Standing("paid", "paid", charge_id),
        made.approval_id: Standing("paid", "paid", "ch_2"),
        refused.approval_id: FAILED,
        edited.approval_id: PAYING,
    }
    before, calls = rows(db, EVERYTHING), list(provider.calls)
    for _ in range(2):
        assert office.settle() == ONE_STILL_PAYING
        assert rows(db, EVERYTHING) == before
        assert provider.calls == calls


@pytest.mark.parametrize("answer", ["a charge is found", "a charge is made", "refused"])
@pytest.mark.parametrize("broken", list(REFUSE))
def test_one_payment_that_cannot_be_settled_does_not_stop_the_others(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    broken: str,
    answer: str,
) -> None:
    first, stuck, last = (cut_off(db, hours * HOUR) for hours in (3, 2, 1))
    if answer == "a charge is found":
        charge(provider, stuck.approval_id)
    if answer == "refused":
        provider.posts = [paystub_app, status(400)]
    db.execute(FAIL)
    db.execute(SKIP)
    db.execute(sql.SQL(REFUSE[broken]).format(sql.Literal(stuck.claim_id)))
    before = everything_about(db, stuck)

    assert office.settle() == Report(paid=2, not_paid=0, still_paying=1)

    assert everything_about(db, stuck) == before
    paid = [one for one in (first, last) if standing(db, one).outcome == "paid"]
    assert paid == [first, last]
    charge_id = str(provider.charges.get(stuck.approval_id, {}).get("charge_id", ""))
    assert (charge_id == "") == (answer == "refused")
    assert lines(caplog, logging.ERROR, stuck.approval_id, charge_id)
    assert not [line for line in complaints(caplog) if stuck.approval_id not in line]
    db.execute(MEND)
    assert office.settle() == ONE_PAID
    assert len(provider.charges) == 3


@pytest.mark.parametrize("answer", ["a charge is found", "a charge is made", "refused"])
def test_a_claim_that_somebody_moves_during_the_question_is_an_error(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    answer: str,
) -> None:
    moved, other = cut_off(db, 2 * HOUR), cut_off(db)
    if answer == "a charge is found":
        charge(provider, moved.approval_id)
    if answer == "refused":
        provider.posts = [status(400)]

    def move() -> None:
        db.execute("UPDATE claims SET state = 'rejected' WHERE claim_id = %s", (moved.claim_id,))

    assert office.settle(hooks=at("response", "GET", move)) == Report(1, 0, 1)

    assert standing(db, moved) == Standing("rejected", None, None)
    assert standing(db, other).outcome == "paid"
    charge_id = str(provider.charges.get(moved.approval_id, {}).get("charge_id", ""))
    assert lines(caplog, logging.ERROR, moved.approval_id, charge_id)


def test_an_edit_during_the_question_does_not_change_what_is_paid(
    db: Conn, provider: Provider, office: Office
) -> None:
    payment = cut_off(db)

    def edit() -> None:
        db.execute("UPDATE claims SET amount_minor = 4200000, claimant = 'zoe'")

    assert office.settle(hooks=at("response", "GET", edit)) == ONE_PAID

    assert provider.bodies == [CHARGE]
    assert standing(db, payment) == Standing("paid", "paid", "ch_1")


@pytest.mark.parametrize(
    "stop_at",
    [
        pytest.param(("request", "POST"), id="frozen before the charge"),
        pytest.param(("response", "POST"), id="frozen after the charge"),
    ],
)
def test_a_payer_that_wakes_up_after_the_settler_gets_the_truth(
    db: Conn, provider: Provider, office: Office, stop_at: tuple[str, str]
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)

    with payer(office, claim, token, stop_at) as running:
        wait_until_frozen(running)
        assert standings(db) == {payment.approval_id: PAYING}
        db.execute(ONE_HOUR_PASSES)
        assert office.settle() == ONE_PAID
        before = rows(db, EVERYTHING)
        running.send_signal(signal.SIGCONT)
        answer, _ = running.communicate(timeout=LIMIT)

    status_code, text = json.loads(answer)
    assert_answer(httpx.Response(status_code, text=text), payment, 200, "paid", "ch_1")
    assert provider.charges == {payment.approval_id: {"charge_id": "ch_1", **CHARGE}}
    assert rows(db, EVERYTHING) == before


REFUSED = [status(400)]
UNCLEAR = [status(504)] * 3


@pytest.mark.parametrize(
    ("payers_posts", "settlers_posts", "since", "status_code", "state"),
    [
        pytest.param(REFUSED, [], "", 200, "paid", id="not paid, but paid"),
        pytest.param(UNCLEAR, [], "", 200, "paid", id="unknown, but paid"),
        pytest.param(REFUSED, REFUSED, "", 402, "submitted", id="not paid"),
        pytest.param(UNCLEAR, REFUSED, "", 402, "submitted", id="unknown, but not paid"),
        pytest.param(REFUSED, REFUSED, "approved", 402, "approved", id="not paid, approved"),
        pytest.param(UNCLEAR, REFUSED, "paid", 402, "paid", id="unknown, and paid since"),
        pytest.param(REFUSED, REFUSED, "paying", 402, "paying", id="not paid, and paying"),
    ],
)
def test_a_slow_payer_answers_with_what_is_on_record(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    payers_posts: list[ASGIApp],
    settlers_posts: list[ASGIApp],
    since: str,
    status_code: int,
    state: str,
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)
    provider.posts = [*payers_posts, *settlers_posts]
    before: list[Any] = []

    def meanwhile() -> None:
        db.execute(ONE_HOUR_PASSES)
        assert office.settle().still_paying == 0
        move_on(db, provider, client, claim, since)
        before.extend([rows(db, EVERYTHING), complaints(caplog)])

    slow = office.interrupted_service(at("response", "GET", meanwhile, nth=len(payers_posts)))
    reply = pay(slow, claim, token)

    charge_id = "ch_1" if status_code == 200 else None
    assert_answer(reply, payment, status_code, state, charge_id)
    assert [rows(db, EVERYTHING), complaints(caplog)] == before


def move_on(db: Conn, provider: Provider, client: Service, claim: Claim, since: str) -> None:
    if since == "rejected":
        db.execute("UPDATE claims SET state = 'rejected'")
    elif since:
        new_token = approved(client, claim, "login-meera")
        if since == "paying":
            provider.posts = list(UNCLEAR)
        if since != "approved":
            pay(client, claim, new_token)
        assert states(db) == [since]


@pytest.mark.parametrize("since", ["", "approved", "paying", "paid", "rejected"])
def test_a_charge_after_a_recorded_failure_is_an_error_and_changes_nothing(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture, since: str
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)
    before: list[Any] = []

    def meanwhile() -> None:
        db.execute(ONE_HOUR_PASSES)
        provider.posts = list(REFUSED)
        assert office.settle() == ONE_NOT_PAID
        move_on(db, provider, client, claim, since)
        before.extend(rows(db, EVERYTHING))
        assert lines(caplog, logging.ERROR) == []

    reply = pay(office.interrupted_service(at("request", "POST", meanwhile)), claim, token)

    assert reply.status_code == 500
    assert rows(db, EVERYTHING) == before
    assert standing(db, payment) == Standing(since or "submitted", "not_paid", None)
    charge_id = str(provider.charges[payment.approval_id]["charge_id"])
    assert lines(caplog, logging.ERROR, payment.approval_id, charge_id)


def test_a_second_charge_for_a_recorded_payment_is_an_error_and_changes_nothing(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture
) -> None:
    client = office.open()
    claim = submitted(client)
    token = approved(client, claim)
    payment = payment_with(token)

    def meanwhile() -> None:
        put_on_record(db, payment, "paid", "paid", "ch_first")

    reply = pay(office.interrupted_service(at("request", "POST", meanwhile)), claim, token)

    assert reply.status_code == 500
    assert standings(db) == {payment.approval_id: Standing("paid", "paid", "ch_first")}
    assert lines(caplog, logging.ERROR, payment.approval_id, "ch_1")


@pytest.mark.parametrize(
    ("posts", "lookups", "moment", "on_record", "is_late"),
    [
        pytest.param([], [], ("response", "POST", 1), "ch_1", False, id="the same charge"),
        pytest.param(REFUSED, [], ("response", "GET", 2), "ch_9", False, id="refused, but paid"),
        pytest.param(UNCLEAR, [], ("response", "GET", 4), "ch_9", False, id="unknown, but paid"),
        pytest.param(REFUSED, [], ("response", "GET", 2), None, False, id="refused twice"),
        pytest.param(UNCLEAR, [], ("response", "GET", 4), None, False, id="unknown, not paid"),
        pytest.param([], [], ("response", "POST", 1), None, True, id="charged, but not paid"),
        pytest.param([], [], ("response", "POST", 1), "ch_9", True, id="another charge"),
        pytest.param(
            [], [status(500)], ("response", "GET", 1), "ch_9", None, id="no answer, but paid"
        ),
        pytest.param(
            [], [status(500)], ("response", "GET", 1), None, None, id="no answer, not paid"
        ),
    ],
)
def test_a_payment_that_somebody_else_settles_during_the_run_is_not_counted(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    posts: list[ASGIApp],
    lookups: list[ASGIApp],
    moment: tuple[str, str, int],
    on_record: str | None,
    is_late: bool | None,
) -> None:
    payment, other = cut_off(db, 2 * HOUR), cut_off(db)
    provider.posts, provider.lookups = list(posts), list(lookups)
    before: list[Any] = []

    def meanwhile() -> None:
        state, outcome = ("submitted", "not_paid") if on_record is None else ("paid", "paid")
        put_on_record(db, payment, state, outcome, on_record)
        before.extend(everything_about(db, payment))

    when, method, nth = moment
    assert office.settle(hooks=at(when, method, meanwhile, nth)) == ONE_PAID

    assert everything_about(db, payment) == before
    assert standing(db, other).outcome == "paid"
    if is_late:
        assert lines(caplog, logging.ERROR, payment.approval_id, "ch_1")
    if is_late is False:
        assert complaints(caplog) == []


def test_a_payment_that_was_settled_before_its_turn_is_skipped(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture
) -> None:
    first, second, third = (cut_off(db, hours * HOUR) for hours in (3, 2, 1))

    def meanwhile() -> None:
        put_on_record(db, second, "paid", "paid", "ch_9")
        put_on_record(db, third, "submitted", "not_paid", None)

    assert office.settle(hooks=at("response", "GET", meanwhile)) == ONE_PAID

    assert {key for _, key in provider.calls} == {first.approval_id}
    logged = " ".join(entry.getMessage() for entry in caplog.records)
    assert second.approval_id not in logged
    assert third.approval_id not in logged


@pytest.mark.parametrize(
    "earlier",
    [
        pytest.param([AMOUNT], id="one"),
        pytest.param([AMOUNT + 1], id="another amount"),
        pytest.param([AMOUNT, AMOUNT], id="two"),
        pytest.param([AMOUNT, None], id="only the first"),
        pytest.param([None, AMOUNT], id="only the second"),
        pytest.param([AMOUNT, status(500)], id="one, and one in doubt"),
        pytest.param([status(500), AMOUNT], id="one in doubt, and one"),
    ],
)
def test_a_late_charge_is_found_before_the_claim_is_paid_again(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    earlier: list[int | ASGIApp | None],
) -> None:
    client = office.open()
    claim = submitted(client)
    failed = failed_before(db, claim["claim_id"], len(earlier))
    known = dict(zip(failed, earlier, strict=True))
    late = {one: charge(provider, one, sum_) for one, sum_ in known.items() if type(sum_) is int}
    give(provider, {one: answer for one, answer in known.items() if callable(answer)})
    token = approved(client, claim)
    payment = payment_with(token)
    questions = [("GET", one) for one in failed]

    def errors_name_every_late_charge(times: int) -> bool:
        named = [
            lines(caplog, logging.ERROR, payment.approval_id, one, charge_id)
            for one, charge_id in late.items()
        ]
        return all(len(found) >= times for found in named)

    assert_answer(pay(client, claim, token), payment, 202, "paying")

    assert sorted(provider.calls) == sorted(questions)
    assert errors_name_every_late_charge(1)
    db.execute(ONE_HOUR_PASSES)
    before = rows(db, EVERYTHING)
    assert standing(db, payment) == PAYING
    for runs in (2, 3):
        provider.calls.clear()
        assert office.settle() == ONE_STILL_PAYING
        assert provider.calls[0] == ("GET", payment.approval_id)
        assert sorted(provider.calls[1:]) == sorted(questions)
        assert errors_name_every_late_charge(runs)
        assert rows(db, EVERYTHING) == before
    assert provider.bodies == []
    assert provider.charges.keys() == late.keys()


@pytest.mark.parametrize(
    ("answer", "named", "place"),
    [
        pytest.param(status(500), "500", 0, id="500 for the first"),
        pytest.param(status(500), "500", 1, id="500 for the second"),
        pytest.param(silence, "ReadTimeout", 0, id="no answer"),
        pytest.param(broken_connection, "RemoteProtocolError", 1, id="broken connection"),
        pytest.param(JSONResponse({"detail": "Not Found"}, 404), "404", 0, id="another 404"),
        pytest.param(Response(status_code=404), "404", 1, id="an empty 404"),
        pytest.param(JSONResponse(NO_SUCH_CHARGE), "200", 0, id="no charge, but 200"),
    ],
)
def test_a_claim_is_not_paid_again_while_an_earlier_payment_is_in_doubt(
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    answer: ASGIApp,
    named: str,
    place: int,
) -> None:
    client = office.open(read_timeout=0.25)
    claim = submitted(client)
    failed = failed_before(db, claim["claim_id"], 2)
    in_doubt = failed[place]
    give(provider, {in_doubt: answer})
    token = approved(client, claim)
    payment = payment_with(token)

    assert_answer(pay(client, claim, token), payment, 202, "paying")

    assert {method for method, _ in provider.calls} == {"GET"}
    parts = (payment.approval_id, in_doubt, named)
    assert len(lines(caplog, logging.WARNING, *parts)) >= 1
    db.execute(ONE_HOUR_PASSES)
    before = rows(db, EVERYTHING)
    assert office.settle(read_timeout=0.25) == ONE_STILL_PAYING
    assert rows(db, EVERYTHING) == before
    assert {method for method, _ in provider.calls} == {"GET"}
    assert len(lines(caplog, logging.WARNING, *parts)) >= 2
    assert lines(caplog, logging.ERROR) == []

    provider.during = None
    assert office.settle() == ONE_PAID
    assert standing(db, payment) == Standing("paid", "paid", "ch_1")
    assert provider.charges.keys() == {payment.approval_id}


@pytest.mark.parametrize("failures", [0, 1], ids=["own question", "question about another"])
def test_a_run_that_lost_its_connection_does_not_pay(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture, failures: int
) -> None:
    payment, other = cut_off(db, 2 * HOUR), cut_off(db)
    failed_before(db, payment.claim_id, failures)
    before = rows(db, EVERYTHING)
    lose_it = at("response", "GET", partial(end_the_settlers_session, db), nth=failures + 1)

    with pytest.raises(psycopg.OperationalError):
        office.settle(hooks=lose_it)

    assert provider.bodies == []
    assert other.approval_id not in {key for _, key in provider.calls}
    assert rows(db, EVERYTHING) == before
    assert lines(caplog, logging.ERROR, payment.approval_id)
    assert office.settle() == Report(paid=2, not_paid=0, still_paying=0)
    assert provider.charges.keys() == {payment.approval_id, other.approval_id}


@pytest.mark.parametrize("method", ["GET", "POST"], ids=["found", "made"])
def test_a_charge_that_a_lost_connection_leaves_unrecorded_is_logged(
    db: Conn, provider: Provider, office: Office, caplog: pytest.LogCaptureFixture, method: str
) -> None:
    payment = cut_off(db)
    charge_id = charge(provider, payment.approval_id) if method == "GET" else "ch_1"

    with pytest.raises(psycopg.OperationalError):
        office.settle(hooks=at("response", method, partial(end_the_settlers_session, db)))

    assert standing(db, payment) == PAYING
    assert lines(caplog, logging.ERROR, payment.approval_id, charge_id)
    assert office.settle() == ONE_PAID
    assert standing(db, payment) == Standing("paid", "paid", charge_id)
    assert len(provider.charges) == 1


@pytest.mark.parametrize("table", ["claims", "approvals"])
def test_a_locked_claim_does_not_hold_up_the_others(
    dsn: str,
    db: Conn,
    provider: Provider,
    office: Office,
    caplog: pytest.LogCaptureFixture,
    table: str,
) -> None:
    locked, free = cut_off(db, 2 * HOUR), cut_off(db)
    hold = sql.SQL("SELECT 1 FROM {} WHERE claim_id = %s FOR UPDATE").format(sql.Identifier(table))

    with psycopg.connect(dsn, application_name="somebody") as somebody:
        somebody.execute(hold, (locked.claim_id,))
        assert office.settle(limit=5) == Report(paid=1, not_paid=0, still_paying=1)
        assert standing(db, locked) == PAYING
        assert standing(db, free).outcome == "paid"

    charge_id = str(provider.charges.get(locked.approval_id, {}).get("charge_id", ""))
    assert lines(caplog, logging.ERROR, locked.approval_id, charge_id)
    assert office.settle() == ONE_PAID
    assert provider.charges.keys() == {locked.approval_id, free.approval_id}


def test_no_transaction_is_open_while_paystub_is_asked(
    db: Conn, provider: Provider, office: Office
) -> None:
    client = office.open()
    claim = submitted(client)
    failed_before(db, claim["claim_id"], 2)
    token = approved(client, claim)
    of_the_service: list[tuple[str, bool]] = []
    provider.posts = list(UNCLEAR)
    provider.during = lambda method: of_the_service.extend(
        (method, in_transaction) for _, in_transaction, _ in rows(db, CONNECTIONS)
    )
    assert pay(client, claim, token).status_code == 202
    assert len(provider.calls) == 8
    assert not [method for method, in_transaction in of_the_service if in_transaction]

    db.execute(ONE_HOUR_PASSES)
    charge(provider, cut_off(db).approval_id)
    cut_off(db)
    provider.calls.clear()
    provider.posts = [status(503)]
    wait_until_nobody_is_connected(db)
    of_the_settler: list[list[tuple[Any, ...]]] = []
    provider.during = lambda method: of_the_settler.append(rows(db, SESSIONS))
    assert office.settle().paid == 3
    only_the_lock_of_the_run = [("idle", False, 1)]
    assert of_the_settler == [only_the_lock_of_the_run] * len(provider.calls)


def test_the_given_clock_and_sleep_are_used_for_the_payment(
    db: Conn, provider: Provider, office: Office
) -> None:
    cut_off(db)
    naps: list[float] = []
    clock = Clock()
    provider.posts = [status(503)] * 2

    assert office.settle(sleep=naps.append, clock=clock) == ONE_PAID
    assert len(naps) == 2

    cut_off(db)
    provider.bodies.clear()
    provider.posts = [status(503)] * 3

    def time_goes_by(method: str) -> None:
        clock.now += 10

    provider.during = time_goes_by
    assert office.settle(sleep=naps.append, clock=clock) == ONE_NOT_PAID
    assert (len(naps), len(provider.bodies)) == (2, 1)


def test_the_list_of_payments_that_are_open_for_long(
    db: Conn, provider: Provider, office: Office
) -> None:
    ages = {
        "apr-second": 2 * HOUR,
        "apr-second-too": 2 * HOUR,
        "apr-fourth": HOUR + MICROSECOND,
        "apr-exactly": HOUR,
        "apr-younger": HOUR - MICROSECOND,
        "apr-first": 3 * HOUR,
        "apr-new": timedelta(0),
        "apr-paid": 4 * HOUR,
        "apr-not-paid": 4 * HOUR,
    }
    payments = {one: cut_off(db, age, approval_id=one, now=NOW) for one, age in ages.items()}
    put_on_record(db, payments["apr-paid"], "paid", "paid", "ch_1")
    put_on_record(db, payments["apr-not-paid"], "submitted", "not_paid", None)
    db.execute(
        "UPDATE claims SET state = 'submitted' WHERE claim_id = %s",
        (payments["apr-second"].claim_id,),
    )
    client = office.open()
    approved(client, submitted(client))
    before = rows(db, EVERYTHING)

    with psycopg.connect(clock_at(db, office.dsn, NOW), autocommit=True) as conn:
        assert open_longer_than(conn, HOUR) == [
            OpenPayment(
                approval_id=one,
                claim_id=payments[one].claim_id,
                spent_by="kiran",
                spent_at=NOW - ages[one],
            )
            for one in ("apr-first", "apr-second", "apr-second-too", "apr-fourth")
        ]
        assert len(open_longer_than(conn, timedelta(0))) == 6
        assert open_longer_than(conn, 3 * HOUR) == []

    assert rows(db, EVERYTHING) == before
    assert provider.calls == []


def test_invalid_settings_are_refused(db: Conn, provider: Provider, office: Office) -> None:
    cut_off(db)
    before = rows(db, EVERYTHING)

    for missing in ("connect", "read", "write", "pool"):
        limits: dict[str, float | None] = dict.fromkeys(("connect", "read", "write", "pool"), 5.0)
        unlimited = office.paystub(httpx.Timeout(**(limits | {missing: None})))
        with pytest.raises(ValueError):
            settle(office.dsn, unlimited)
    for negative in (-MICROSECOND, -HOUR):
        with pytest.raises(ValueError):
            office.settle(after=negative)
        with pytest.raises(ValueError):
            open_longer_than(db, negative)

    assert provider.calls == []
    assert rows(db, EVERYTHING) == before
