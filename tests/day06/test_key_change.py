"""A6.6: tests of token keys that count for a period, and of the change from one to the next."""

import logging
import secrets
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any

import httpx
import psycopg
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from training.day05.anchors import as_text, key_id_of
from training.day05.trusted_keys import PublicKey, TrustedKey
from training.day06 import keys as keys_module
from training.day06.api import create_app
from training.day06.keys import TIME_TO_RESTART, changed_keys, signing_key, trusted_keys
from training.day06.tokens import TokenInvalid, TokenSigner, verify

BEGIN = datetime(2026, 1, 1, tzinfo=UTC)
CHANGE = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
LIFE = timedelta(minutes=10)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
CLIENTS = {"asha": "asha", "farid": "farid"}
OUTSIDE = "token refused: signed outside the period of its key"

OLD = Ed25519PrivateKey.generate()
NEW = Ed25519PrivateKey.generate()


@pytest.fixture
def keys() -> dict[str, PublicKey]:
    return {
        "old": TrustedKey(OLD.public_key(), BEGIN, CHANGE),
        "new": TrustedKey(NEW.public_key(), CHANGE),
    }


def signed(
    at: datetime, kid: str = "old", key: Ed25519PrivateKey = OLD, life: timedelta = LIFE
) -> str:
    claims = {"iss": "approvals", "aud": "payouts", "jti": "apr-1"}
    return TokenSigner(key, kid).sign({**claims, "exp": ceil((at + life).timestamp())})


def is_accepted(token: str, keys: dict[str, PublicKey], now: datetime) -> bool:
    try:
        verify(token, keys, issuer="approvals", audience="payouts", now=now, life=LIFE)
    except TokenInvalid:
        return False
    return True


@pytest.mark.parametrize("before", [SECOND, timedelta(milliseconds=1), MINUTE, 9 * MINUTE])
def test_a_token_signed_before_the_change_is_valid_until_it_expires(
    keys: dict[str, PublicKey], before: timedelta
) -> None:
    token = signed(CHANGE - before)
    expires = CHANGE - before + LIFE
    assert is_accepted(token, keys, CHANGE)
    assert is_accepted(token, keys, expires - SECOND)
    assert not is_accepted(token, keys, expires + MINUTE)


@pytest.mark.parametrize("after", [SECOND, MINUTE, LIFE, timedelta(days=30)])
def test_a_token_signed_by_a_retired_key_is_refused(
    keys: dict[str, PublicKey], after: timedelta, caplog: pytest.LogCaptureFixture
) -> None:
    at = CHANGE + after
    assert is_accepted(signed(at), {"old": OLD.public_key()}, at)
    caplog.clear()
    assert not is_accepted(signed(at), keys, at)
    assert caplog.messages == [OUTSIDE]


def test_a_thief_with_the_retired_key_cannot_lie_about_the_time(
    keys: dict[str, PublicKey],
) -> None:
    later = CHANGE + timedelta(days=30)
    for life in (MINUTE, LIFE, timedelta(days=60)):
        assert not is_accepted(signed(later, life=life), keys, later)


@pytest.mark.demonstration
def test_a_thief_can_still_sign_until_the_last_honest_token_expires(
    keys: dict[str, PublicKey],
) -> None:
    at = CHANGE + 5 * MINUTE
    token = signed(at, life=4 * MINUTE)
    assert is_accepted(token, keys, at)
    del keys["old"]
    assert not is_accepted(token, keys, at)


@pytest.mark.parametrize(("offset", "accepted"), [(-SECOND, False), (0 * SECOND, True)])
def test_a_new_key_counts_from_its_first_second(
    keys: dict[str, PublicKey], offset: timedelta, accepted: bool
) -> None:
    at = CHANGE + offset
    assert is_accepted(signed(at, "new", NEW), keys, at + SECOND) is accepted
    fraction = timedelta(milliseconds=1)
    assert is_accepted(signed(CHANGE + fraction, "new", NEW), keys, CHANGE + SECOND)


def test_a_key_that_is_removed_counts_no_more_at_once(
    keys: dict[str, PublicKey], caplog: pytest.LogCaptureFixture
) -> None:
    token = signed(CHANGE - MINUTE)
    assert is_accepted(token, keys, CHANGE)
    del keys["old"]
    caplog.clear()
    assert not is_accepted(token, keys, CHANGE)
    assert caplog.messages == ["token refused: unknown key id"]


def test_a_period_does_not_replace_the_signature(keys: dict[str, PublicKey]) -> None:
    assert not is_accepted(signed(CHANGE - MINUTE, "old", NEW), keys, CHANGE)
    assert not is_accepted(signed(CHANGE + MINUTE, "new", OLD), keys, CHANGE + MINUTE)


def test_open_ends_and_keys_without_a_period_have_no_limit() -> None:
    for key in (OLD.public_key(), TrustedKey(OLD.public_key())):
        for at in (BEGIN - timedelta(days=9000), CHANGE, CHANGE + timedelta(days=9000)):
            assert is_accepted(signed(at), {"old": key}, at)


def test_a_key_with_a_period_needs_the_life_of_a_token(keys: dict[str, PublicKey]) -> None:
    with pytest.raises(ValueError, match="how long a token lives"):
        verify(signed(CHANGE), keys, issuer="approvals", audience="payouts", now=CHANGE)


type Open = Callable[..., TestClient]


@pytest.fixture
def open_service(dsn: str) -> Iterator[Open]:
    with ExitStack() as stack:

        def open_it(signer: TokenSigner, keys: dict[str, PublicKey], **more: Any) -> TestClient:
            paystub = httpx.Client(base_url="http://127.0.0.1:9", timeout=1)
            stack.enter_context(paystub)
            app = create_app(
                dsn, CLIENTS, {"farid": 10**6}, signer, keys, paystub, sleep=lambda _: None, **more
            )
            return TestClient(app)

        yield open_it


def submitted(service: TestClient) -> dict[str, Any]:
    headers = {"Authorization": "Bearer asha", "Idempotency-Key": secrets.token_hex(8)}
    body = {"amount_minor": 420000, "currency": "INR"}
    claim: dict[str, Any] = service.post("/claims", headers=headers, json=body).json()
    return claim


def approve(service: TestClient, claim: dict[str, Any]) -> Any:
    return service.post(
        f"/claims/{claim['claim_id']}/approval",
        headers={"Authorization": "Bearer farid"},
        json={"request_hash": claim["request_hash"]},
    )


def pay(service: TestClient, claim: dict[str, Any], token: str) -> Any:
    wanted = {"payee": "asha", "amount_minor": 420000, "currency": "INR", "approval": token}
    headers = {"Authorization": "Bearer asha"}
    return service.post(f"/claims/{claim['claim_id']}/payment", headers=headers, json=wanted)


def test_an_approval_from_before_the_change_is_paid_by_the_new_service(
    open_service: Open,
) -> None:
    now = datetime.now(UTC)
    keys: dict[str, PublicKey] = {
        "old": TrustedKey(OLD.public_key(), None, now + MINUTE),
        "new": TrustedKey(NEW.public_key(), now - MINUTE),
    }
    before = open_service(TokenSigner(OLD, "old"), {"old": OLD.public_key()})
    after = open_service(TokenSigner(NEW, "new"), keys)
    first, second = submitted(before), submitted(after)
    old_token = approve(before, first).json()["token"]
    new_token = approve(after, second).json()["token"]
    assert pay(after, first, old_token).status_code == 202
    assert pay(after, second, new_token).status_code == 202
    assert pay(before, second, new_token).json()["code"] == "TOKEN_INVALID"


def test_after_a_leak_the_old_approvals_are_worth_nothing(open_service: Open) -> None:
    keys: dict[str, PublicKey] = {"old": OLD.public_key(), "new": NEW.public_key()}
    service = open_service(TokenSigner(OLD, "old"), keys)
    claim = submitted(service)
    token = approve(service, claim).json()["token"]
    del keys["old"]
    assert pay(service, claim, token).json()["code"] == "TOKEN_INVALID"


def test_a_service_whose_key_has_retired_approves_nothing(dsn: str, open_service: Open) -> None:
    now = datetime.now(UTC)
    clock = [now]
    keys: dict[str, PublicKey] = {"old": TrustedKey(OLD.public_key(), None, now + MINUTE)}
    service = open_service(TokenSigner(OLD, "old"), keys, now=lambda: clock[0])
    claim = submitted(service)
    clock[0] += MINUTE
    answer = approve(service, claim)
    assert (answer.status_code, answer.json()["code"]) == (503, "SIGNING_KEY_RETIRED")
    with psycopg.connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM approvals").fetchone() == (0,)
    clock[0] = now
    assert approve(service, claim).status_code == 201
    keys.clear()
    assert approve(service, submitted(service)).status_code == 503


def test_a_service_does_not_start_with_a_key_that_has_retired(open_service: Open) -> None:
    ended = datetime.now(UTC) - MINUTE
    with pytest.raises(ValueError, match="do not verify"):
        open_service(TokenSigner(OLD, "old"), {"old": TrustedKey(OLD.public_key(), None, ended)})


@pytest.fixture
def environment(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setenv("APPROVAL_SIGNING_KEY", OLD.private_bytes_raw().hex())
    monkeypatch.delenv("APPROVAL_PUBLIC_KEYS", raising=False)
    return monkeypatch


def take_over(
    environment: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *arguments: str
) -> tuple[TokenSigner, dict[str, PublicKey]]:
    environment.setattr("sys.argv", ["keys", *arguments])
    keys_module.main()
    for line in capsys.readouterr().out.splitlines():
        name, _, value = line.removeprefix("export ").partition("=")
        assert OLD.private_bytes_raw().hex() not in value
        environment.setenv(name, value)
    signing = signing_key()
    return TokenSigner(signing, key_id_of(signing.public_key())), trusted_keys(signing)


def test_the_command_keeps_the_old_key_for_a_while(
    environment: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC)
    old_kid = key_id_of(OLD.public_key())
    signer, keys = take_over(environment, capsys)
    assert is_accepted(signed(now, old_kid), keys, now + MINUTE)
    late = now + TIME_TO_RESTART + MINUTE
    assert not is_accepted(signed(late, old_kid), keys, late)
    fresh = signer.sign(
        {
            "iss": "approvals",
            "aud": "payouts",
            "jti": "apr-1",
            "exp": ceil((now + LIFE).timestamp()),
        }
    )
    assert is_accepted(fresh, keys, now)
    first_end = keys[old_kid]
    _, keys = take_over(environment, capsys)
    assert len(keys) == 3
    assert keys[old_kid] == first_end


def test_the_new_key_counts_although_the_clock_of_the_database_is_behind(
    environment: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    signer, keys = take_over(environment, capsys)
    behind = datetime.now(UTC) - 30 * SECOND
    token = signed(behind, signer.kid, signing_key())
    assert is_accepted(token, keys, datetime.now(UTC))


def test_a_key_that_ends_sooner_anyway_keeps_its_end(
    environment: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sooner = TrustedKey(OLD.public_key(), None, datetime.now(UTC).replace(microsecond=0) + MINUTE)
    environment.setenv("APPROVAL_PUBLIC_KEYS", as_text(sooner))
    _, keys = take_over(environment, capsys)
    assert keys[key_id_of(OLD.public_key())] == sooner


def test_the_command_drops_a_leaked_key(
    environment: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    signer, keys = take_over(environment, capsys, "--leaked")
    assert list(keys) == [signer.kid]


@pytest.mark.parametrize("value", ["", "abc", "0" * 63, "0" * 63 + "x"])
def test_a_malformed_signing_key_is_refused_and_not_shown(
    environment: pytest.MonkeyPatch, value: str
) -> None:
    environment.setenv("APPROVAL_SIGNING_KEY", value)
    with pytest.raises(ValueError, match="APPROVAL_SIGNING_KEY must be") as caught:
        changed_keys(has_leaked=False)
    assert not value or value not in str(caught.value)


def test_no_key_reaches_the_log(
    environment: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    signer, keys = take_over(environment, capsys)
    is_accepted(signed(CHANGE), keys, CHANGE)
    assert signing_key().private_bytes_raw().hex() not in caplog.text + repr(signer) + repr(keys)
