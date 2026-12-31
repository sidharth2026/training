"""A6.5: tests of the password and the one-time code that an approver needs."""

import json
import logging
import secrets
import traceback
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from threading import Barrier
from typing import Any, Literal

import httpx
import psycopg
import pytest
from argon2 import PasswordHasher, Type, extract_parameters
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from pydantic import SecretStr

from training.day02.transactions import Conn
from training.day06.api import create_app
from training.day06.identity import (
    ATTEMPTS_COUNT_FOR,
    MOST_ATTEMPTS,
    Approvers,
    NotProven,
    address_for_an_app,
    code_for,
    interval_at,
    use_code,
)
from training.day06.tokens import TokenSigner

NOON = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
INTERVAL = timedelta(seconds=30)
PASSWORD = "correct horse battery staple"
NAMES = ["asha", "farid", "meera", "nadia"]
REFUSED = {"code": "APPROVER_NOT_PROVEN", "detail": "the password or the code is not right"}

QUICK_MEMORY = 8

RFC_6238_SECRET = b"12345678901234567890"
RFC_6238_EXAMPLES = {
    59: "94287082",
    1111111109: "07081804",
    1111111111: "14050471",
    1234567890: "89005924",
    2000000000: "69279037",
    20000000000: "65353130",
}


class CountingHasher(PasswordHasher):
    def __init__(self) -> None:
        super().__init__(time_cost=1, memory_cost=QUICK_MEMORY, parallelism=1)
        self.verified = 0

    def verify(self, hash: str | bytes, password: str | bytes) -> Literal[True]:
        self.verified += 1
        return super().verify(hash, password)


@dataclass
class Clock:
    now: datetime = NOON


@dataclass
class Office:
    dsn: str
    client: TestClient
    hasher: CountingHasher
    clock: Clock
    secrets: dict[str, bytes] = field(default_factory=dict)

    def claim(self) -> dict[str, Any]:
        headers = {"Authorization": "Bearer asha", "Idempotency-Key": secrets.token_hex(8)}
        body = {"amount_minor": 420000, "currency": "INR"}
        shown: dict[str, Any] = self.client.post("/claims", headers=headers, json=body).json()
        return shown

    def code(self, name: str = "farid", intervals: int = 0) -> str:
        return code_for(self.secrets[name], interval_at(self.clock.now) + intervals)

    def approve(self, claim: dict[str, Any], name: str = "farid", **proof: Any) -> httpx.Response:
        answer: httpx.Response = self.client.post(
            f"/claims/{claim['claim_id']}/approval",
            headers={"Authorization": f"Bearer {name}", "Content-Type": "application/json"},
            content=json.dumps({"request_hash": claim["request_hash"], **proof}),
        )
        return answer


@pytest.fixture
def db(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture
def office(dsn: str, db: Conn) -> Iterator[Office]:
    key = Ed25519PrivateKey.generate()
    hasher, clock = CountingHasher(), Clock()
    approvers = Approvers(hasher)
    with httpx.Client(base_url="http://127.0.0.1:9", timeout=1) as paystub:
        app = create_app(
            dsn,
            {name: name for name in NAMES},
            dict.fromkeys(NAMES, 10**7),
            TokenSigner(key, "k1"),
            {"k1": key.public_key()},
            paystub,
            approvers=approvers,
            now=lambda: clock.now,
        )
        office = Office(dsn, TestClient(app, raise_server_exceptions=False), hasher, clock)
        for name in ("farid", "meera"):
            office.secrets[name] = approvers.enrol(db, name, SecretStr(PASSWORD))
        yield office


def test_the_examples_of_rfc_6238_come_out_the_same() -> None:
    for seconds, code in RFC_6238_EXAMPLES.items():
        assert code_for(RFC_6238_SECRET, seconds // 30, digits=8) == code


def test_a_password_and_a_code_approve_a_claim(office: Office) -> None:
    claim = office.claim()
    answer = office.approve(claim, password=PASSWORD, code=office.code())
    assert answer.status_code == 201
    assert answer.json()["token"]


def test_a_password_is_stored_as_argon2id_with_its_own_salt(db: Conn) -> None:
    approvers = Approvers()
    for name in ("one", "two"):
        approvers.enrol(db, name, SecretStr(PASSWORD))
    first, second = (
        stored for (stored,) in db.execute("SELECT password_hash FROM approvers ORDER BY name")
    )
    assert first != second
    parameters = extract_parameters(first)
    assert parameters.type is Type.ID
    assert parameters.memory_cost >= 64 * 1024
    assert PASSWORD not in first


def wrong_proofs(office: Office) -> dict[str, tuple[str, dict[str, Any]]]:
    good = {"password": PASSWORD, "code": office.code()}
    return {
        "wrong password": ("farid", {**good, "password": "correct horse battery stapl"}),
        "wrong code": ("farid", {**good, "code": f"{(int(good['code']) + 1) % 10**6:06}"}),
        "the code of somebody else": ("farid", {**good, "code": office.code("meera")}),
        "no password": ("farid", {"code": good["code"]}),
        "no code": ("farid", {"password": PASSWORD}),
        "nothing": ("farid", {}),
        "not enrolled": ("nadia", good),
        "digits that are not ASCII": (
            "farid",
            {**good, "code": good["code"].translate(str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩"))},
        ),
        "a line end behind the code": ("farid", {**good, "code": good["code"] + "\n"}),
        "a letter behind the code": ("farid", {**good, "code": good["code"] + "\u00e9"}),
        "half a character": ("farid", {**good, "password": "\ud800" + PASSWORD}),
        "a very long password": ("farid", {**good, "password": PASSWORD * 1000}),
    }


@pytest.mark.parametrize(
    "what",
    [
        "wrong password",
        "wrong code",
        "the code of somebody else",
        "no password",
        "no code",
        "nothing",
        "not enrolled",
        "digits that are not ASCII",
        "a line end behind the code",
        "a letter behind the code",
        "half a character",
        "a very long password",
    ],
)
def test_every_wrong_proof_gets_the_same_answer_and_the_same_work(
    office: Office, what: str
) -> None:
    claim = office.claim()
    name, proof = wrong_proofs(office)[what]
    before = office.hasher.verified
    answer = office.approve(claim, name, **proof)
    assert (answer.status_code, answer.json()) == (403, REFUSED)
    assert office.hasher.verified == before + 1
    shown = office.client.get(
        f"/claims/{claim['claim_id']}", headers={"Authorization": "Bearer farid"}
    )
    assert shown.json()["state"] == "submitted"


def test_a_code_is_accepted_once_within_its_interval(office: Office) -> None:
    first, second = office.claim(), office.claim()
    code = office.code()
    assert office.approve(first, password=PASSWORD, code=code).status_code == 201
    office.clock.now += timedelta(seconds=20)
    assert office.approve(second, password=PASSWORD, code=code).json() == REFUSED
    office.clock.now += INTERVAL
    assert office.approve(second, password=PASSWORD, code=code).json() == REFUSED
    assert office.approve(second, password=PASSWORD, code=office.code()).status_code == 201


def test_an_older_code_does_not_work_after_a_newer_one(office: Office) -> None:
    older = office.code(intervals=-1)
    proof = {"password": PASSWORD, "code": office.code()}
    assert office.approve(office.claim(), **proof).status_code == 201
    assert office.approve(office.claim(), password=PASSWORD, code=older).json() == REFUSED


def test_several_claims_at_once_with_one_code_give_one_approval(office: Office) -> None:
    claims = [office.claim() for _ in range(MOST_ATTEMPTS)]
    code = office.code()
    gate = Barrier(len(claims), timeout=10)

    def approve(claim: dict[str, Any]) -> int:
        gate.wait()
        return office.approve(claim, password=PASSWORD, code=code).status_code

    with ThreadPoolExecutor(len(claims)) as pool:
        assert sorted(pool.map(approve, claims)) == [201] + [403] * (len(claims) - 1)


def test_a_code_that_was_checked_twice_is_still_used_once(office: Office, db: Conn) -> None:
    approvers = Approvers(office.hasher)
    code = SecretStr(office.code())
    first, second = (
        approvers.prove(db, "farid", SecretStr(PASSWORD), code, NOON) for _ in range(2)
    )
    use_code(db, first)
    with pytest.raises(NotProven):
        use_code(db, second)


def test_codes_that_were_used_before_count_as_attempts(office: Office) -> None:
    older, used = office.code(intervals=-1), office.code()
    assert office.approve(office.claim(), password=PASSWORD, code=used).status_code == 201
    claim = office.claim()
    for code in [older, used] * MOST_ATTEMPTS:
        assert office.approve(claim, password=PASSWORD, code=code).json() == REFUSED
    office.clock.now += INTERVAL
    assert office.approve(claim, password=PASSWORD, code=office.code()).json() == REFUSED


@pytest.mark.parametrize(
    ("intervals", "status_code"), [(-2, 403), (-1, 201), (0, 201), (1, 201), (2, 403)]
)
def test_one_interval_either_side_is_accepted(
    office: Office, intervals: int, status_code: int
) -> None:
    code = office.code(intervals=intervals)
    answer = office.approve(office.claim(), password=PASSWORD, code=code)
    assert answer.status_code == status_code


def test_a_refused_approval_does_not_use_up_the_code(office: Office) -> None:
    claim = office.claim()
    proof = {"password": PASSWORD, "code": office.code()}
    changed = {**claim, "request_hash": "0" * 64}
    assert office.approve(changed, **proof).json()["code"] == "CLAIM_CHANGED"
    assert office.approve(claim, **proof).status_code == 201


def test_too_many_attempts_stop_even_the_right_proof_for_a_while(office: Office) -> None:
    claim = office.claim()
    for _ in range(MOST_ATTEMPTS):
        assert office.approve(claim, password="wrong", code="000000").json() == REFUSED
    assert office.approve(claim, password=PASSWORD, code=office.code()).json() == REFUSED
    assert office.approve(claim, "meera", password=PASSWORD, code=office.code("meera")).is_success
    office.clock.now += ATTEMPTS_COUNT_FOR - timedelta(seconds=1)
    other = office.claim()
    assert office.approve(other, password=PASSWORD, code=office.code()).json() == REFUSED
    office.clock.now += timedelta(seconds=1)
    assert office.approve(other, password=PASSWORD, code=office.code()).status_code == 201


def test_guesses_sent_at_once_are_all_counted(office: Office, db: Conn) -> None:
    claim = office.claim()
    before = office.clock.now
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: office.approve(claim, password=PASSWORD, code="0"), range(16)))
    assert office.clock.now == before
    assert db.execute("SELECT attempts FROM approvers WHERE name = 'farid'").fetchone() == (16,)
    assert office.approve(claim, password=PASSWORD, code=office.code()).json() == REFUSED


def test_a_good_proof_forgets_earlier_mistakes(office: Office) -> None:
    for _ in range(3):
        for _ in range(MOST_ATTEMPTS - 1):
            office.approve(office.claim(), password="wrong", code="000000")
        proof = {"password": PASSWORD, "code": office.code()}
        assert office.approve(office.claim(), **proof).status_code == 201
        office.clock.now += INTERVAL


def test_the_proof_comes_before_everything_about_the_claim(office: Office) -> None:
    unknown = {"claim_id": "clm-unknown", "request_hash": "0" * 64}
    assert office.approve(unknown, password="wrong", code="0").json() == REFUSED


def test_the_password_may_be_typed_in_either_spelling(office: Office, db: Conn) -> None:
    office.secrets["nadia"] = Approvers(office.hasher).enrol(
        db, "nadia", SecretStr("caf\u00e9 caf\u00e9 caf\u00e9")
    )
    proof = {"password": "cafe\u0301 cafe\u0301 cafe\u0301", "code": office.code("nadia")}
    assert office.approve(office.claim(), "nadia", **proof).status_code == 201


def test_an_old_hash_is_made_stronger_at_the_next_good_proof(office: Office, db: Conn) -> None:
    db.execute(
        "UPDATE approvers SET password_hash = %s WHERE name = 'farid'",
        (PasswordHasher(time_cost=1, memory_cost=16, parallelism=1).hash(PASSWORD),),
    )
    for _ in range(2):
        proof = {"password": PASSWORD, "code": office.code()}
        assert office.approve(office.claim(), **proof).status_code == 201
        row = db.execute("SELECT password_hash FROM approvers WHERE name = 'farid'").fetchone()
        assert row is not None
        assert extract_parameters(row[0]).memory_cost == QUICK_MEMORY
        office.clock.now += INTERVAL


@pytest.mark.parametrize("broken", [False, True])
def test_no_password_code_or_secret_is_logged_or_answered(
    office: Office, db: Conn, caplog: pytest.LogCaptureFixture, broken: bool
) -> None:
    caplog.set_level(logging.DEBUG)
    claim = office.claim()
    said = []
    if broken:
        db.execute("ALTER TABLE approvers ADD CHECK (attempts < 1) NOT VALID")
    good = {"password": PASSWORD, "code": office.code()}
    for name, proof in [
        *wrong_proofs(office).values(),
        ("farid", {"password": 5, "code": [1]}),
        ("farid", good),
    ]:
        said.append(office.approve(claim, name, **proof).text)
    if broken:
        with pytest.raises(RuntimeError) as caught:
            Approvers(office.hasher).prove(db, "farid", SecretStr(PASSWORD), SecretStr("1"), NOON)
        said.append("".join(traceback.format_exception(caught.value)))
        assert "check constraint" in said[-1]
    said += [record.getMessage() + str(record.exc_text) for record in caplog.records]
    hidden = [PASSWORD[:12], office.code(), office.code("meera")]
    for secret in office.secrets.values():
        hidden += [secret.hex(), address_for_an_app("x", secret).split("=")[1][:16]]
    assert [one for one in said if any(secret in one for secret in hidden)] == []


def test_a_failed_enrolment_does_not_show_what_was_to_be_stored(db: Conn) -> None:
    db.execute("ALTER TABLE approvers ADD CHECK (name <> 'farid')")
    with pytest.raises(RuntimeError) as caught:
        Approvers(CountingHasher()).enrol(db, "farid", SecretStr(PASSWORD))
    assert "argon2" not in str(caught.value)
    assert caught.value.__cause__ is None
    assert caught.value.__suppress_context__


@pytest.mark.parametrize("password", ["", "elevenchars", "x" * 1001])
def test_a_password_that_is_too_short_or_too_long_is_not_enrolled(db: Conn, password: str) -> None:
    with pytest.raises(ValueError, match="12 to 1000 characters"):
        Approvers(CountingHasher()).enrol(db, "farid", SecretStr(password))


def test_nobody_is_enrolled_twice(office: Office, db: Conn) -> None:
    with pytest.raises(ValueError, match="enrolled already"):
        Approvers(office.hasher).enrol(db, "farid", SecretStr("another long password"))
    proof = {"password": PASSWORD, "code": office.code()}
    assert office.approve(office.claim(), **proof).status_code == 201


def test_the_reason_is_only_in_the_log(office: Office, caplog: pytest.LogCaptureFixture) -> None:
    claim = office.claim()
    reasons: dict[str, Callable[[], object]] = {
        "wrong password": lambda: office.approve(claim, password="wrong", code=office.code()),
        "wrong code": lambda: office.approve(claim, password=PASSWORD, code="1"),
        "not enrolled": lambda: office.approve(claim, "nadia", password=PASSWORD, code="1"),
    }
    for reason, attempt in reasons.items():
        caplog.clear()
        attempt()
        [message] = [record.getMessage() for record in caplog.records if "identity" in record.name]
        assert message.endswith(f"is not proven: {reason}")


def test_not_proven_says_nothing_more(office: Office, db: Conn) -> None:
    with pytest.raises(NotProven) as caught:
        Approvers(office.hasher).prove(db, "farid", SecretStr("x"), SecretStr("y"), NOON)
    assert str(caught.value) == "APPROVER_NOT_PROVEN"
