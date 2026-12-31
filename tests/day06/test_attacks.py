"""A6.2: the known attacks on signed tokens. WEAKENED=1 runs them against the weakened copy."""

import base64
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import jwt
import jwt.api_jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.day06 import weakened
from tests.day06.weakened import Hole
from training.day06.tokens import TokenInvalid, verify

NOW = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
IN_TEN_MINUTES = int(NOW.timestamp()) + 600
IS_WEAKENED = "WEAKENED" in os.environ

HEADER: dict[str, Any] = {"alg": "EdDSA", "kid": "k1", "typ": "JWT"}
CLAIMS: dict[str, Any] = {
    "iss": "approvals",
    "aud": "payouts",
    "sub": "claim-17",
    "jti": "apr-0042",
    "exp": IN_TEN_MINUTES,
}
FORGED = CLAIMS | {"sub": "claim-99"}

type Verify = Callable[[str], dict[str, Any]]


@dataclass(frozen=True)
class World:
    folder: Path
    ours: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)
    attackers: Ed25519PrivateKey = field(default_factory=Ed25519PrivateKey.generate)

    def verify(self, token: str) -> dict[str, Any]:
        if IS_WEAKENED:
            return self.weakened(*Hole)(token)
        return verify(token, self.keys, issuer="approvals", audience="payouts", now=NOW)

    def weakened(self, *holes: Hole) -> Verify:
        return partial(
            weakened.verify,
            keys=self.keys,
            issuer="approvals",
            audience="payouts",
            now=NOW,
            holes=holes,
            key_folder=self.folder / "keys",
        )

    @property
    def keys(self) -> dict[str, Any]:
        return {"k1": self.ours.public_key()}


@dataclass(frozen=True)
class Attack:
    hole: Hole
    reason: str
    token: Callable[[World], str]


ATTACKS: dict[str, Attack] = {}


def attack(hole: Hole, reason: str) -> Callable[[Callable[[World], str]], None]:
    def remember(token: Callable[[World], str]) -> None:
        ATTACKS[token.__name__] = Attack(hole, reason, token)

    return remember


def segment(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def unsigned(header: dict[str, Any], claims: dict[str, Any]) -> str:
    return ".".join(segment(json.dumps(part).encode()) for part in (header, claims))


def signed(key: Ed25519PrivateKey, claims: dict[str, Any], **header: Any) -> str:
    text = unsigned(HEADER | header, claims)
    return f"{text}.{segment(key.sign(text.encode()))}"


def without(name: str) -> dict[str, Any]:
    return {key: value for key, value in CLAIMS.items() if key != name}


def signed_with_the_public_key(world: World, encoding: Encoding, form: PublicFormat) -> str:
    text = unsigned(HEADER | {"alg": "HS256"}, FORGED)
    secret = world.ours.public_key().public_bytes(encoding, form)
    return f"{text}.{segment(hmac.digest(secret, text.encode(), hashlib.sha256))}"


@attack(Hole.UNSIGNED_IS_FINE, "unexpected algorithm")
def alg_none(world: World) -> str:
    return f"{unsigned(HEADER | {'alg': 'none'}, FORGED)}."


@attack(Hole.HEADER_PICKS_THE_ALGORITHM, "unexpected algorithm")
def algorithm_confusion_with_the_raw_key(world: World) -> str:
    return signed_with_the_public_key(world, Encoding.Raw, PublicFormat.Raw)


@attack(Hole.HEADER_PICKS_THE_ALGORITHM, "unexpected algorithm")
def algorithm_confusion_with_the_key_file(world: World) -> str:
    return signed_with_the_public_key(world, Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)


@attack(Hole.KEY_FROM_THE_HEADER, "unknown key id")
def key_injection_in_the_header(world: World) -> str:
    public = segment(world.attackers.public_key().public_bytes_raw())
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": public}
    return signed(world.attackers, FORGED, kid="attacker", jwk=jwk)


@attack(Hole.KID_IS_A_FILE_NAME, "unknown key id")
def key_injection_through_a_file_name(world: World) -> str:
    uploaded = world.folder / "uploads" / "holiday.jpg"
    uploaded.write_bytes(world.attackers.public_key().public_bytes_raw())
    return signed(world.attackers, FORGED, kid="../uploads/holiday.jpg")


@attack(Hole.KID_IN_A_QUERY, "unknown key id")
def key_injection_through_a_query(world: World) -> str:
    public = world.attackers.public_key().public_bytes_raw().hex()
    return signed(world.attackers, FORGED, kid=f"' UNION SELECT '{public}' --")


@attack(Hole.CLAIMS_BEFORE_SIGNATURE, "signature does not verify")
def claims_read_before_verification(world: World) -> str:
    return signed(world.attackers, FORGED | {"aud": "refunds"})


@attack(Hole.WRONG_SIGNATURE_IS_FINE, "signature does not verify")
def signed_by_a_stranger_under_a_known_key_id(world: World) -> str:
    return signed(world.attackers, FORGED)


@attack(Hole.ANY_AUDIENCE, "another audience")
def wrong_audience(world: World) -> str:
    return signed(world.ours, CLAIMS | {"aud": "newsletter"})


@attack(Hole.NO_AUDIENCE_IS_FINE, "another audience")
def no_audience(world: World) -> str:
    return signed(world.ours, without("aud"))


@attack(Hole.ANY_ISSUER, "another issuer")
def wrong_issuer(world: World) -> str:
    return signed(world.ours, CLAIMS | {"iss": "test-system"})


@attack(Hole.NO_EXPIRY_IS_FINE, "expired or without expiry")
def no_expiry(world: World) -> str:
    return signed(world.ours, without("exp"))


@attack(Hole.EXPIRY_MAY_BE_TEXT, "expired or without expiry")
def expiry_as_text(world: World) -> str:
    return signed(world.ours, CLAIMS | {"exp": str(IN_TEN_MINUTES)})


@attack(Hole.EXPIRED_IS_FINE, "expired or without expiry")
def expired(world: World) -> str:
    return signed(world.ours, CLAIMS | {"exp": int(NOW.timestamp()) - 30})


@attack(Hole.MANY_SPELLINGS, "not a compact token")
def another_spelling_of_a_used_token(world: World) -> str:
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    token = signed(world.ours, CLAIMS)
    return token[:-1] + alphabet[alphabet.index(token[-1]) + 1]


@pytest.fixture
def world(tmp_path: Path) -> World:
    (tmp_path / "keys").mkdir()
    (tmp_path / "uploads").mkdir()
    return World(tmp_path)


def assert_refused(
    verify: Verify, token: str, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.clear()
    with pytest.raises(TokenInvalid):
        verify(token)
    assert caplog.messages == [f"token refused: {reason}"]


def claims_in(token: str) -> dict[str, Any]:
    text = token.split(".")[1]
    claims: dict[str, Any] = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))
    return claims


@pytest.mark.parametrize("name", ATTACKS)
def test_the_attack_is_refused(name: str, world: World, caplog: pytest.LogCaptureFixture) -> None:
    chosen = ATTACKS[name]
    assert_refused(world.verify, chosen.token(world), chosen.reason, caplog)


@pytest.mark.parametrize("name", ATTACKS)
def test_the_attack_gets_through_its_own_hole(
    name: str, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    chosen = ATTACKS[name]
    token = chosen.token(world)
    holed = world.weakened(chosen.hole)
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        assert_refused(holed, token, chosen.reason, caplog)
    if chosen.hole is Hole.CLAIMS_BEFORE_SIGNATURE:
        assert caplog.messages == ["token refused: another audience"]
    else:
        assert holed(token) == claims_in(token)


def test_every_hole_has_an_attack() -> None:
    assert {chosen.hole for chosen in ATTACKS.values()} == set(Hole)


def test_each_attack_finds_one_kind_of_mistake(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    for name, chosen in ATTACKS.items():
        token = chosen.token(world)
        found = set()
        for hole in Hole:
            try:
                assert_refused(world.weakened(hole), token, chosen.reason, caplog)
            except (AssertionError, pytest.fail.Exception):
                found.add(hole)
        assert found - {Hole.WRONG_SIGNATURE_IS_FINE} <= {chosen.hole}, name
        assert chosen.hole in found, name


def test_all_of_them_fail_against_the_weakened_copy() -> None:
    only_the_attacks = ["-k", "test_the_attack_is_refused"]
    quietly = ["-q", "--tb=no", "-p", "no:cacheprovider"]
    run = subprocess.run(
        [sys.executable, "-m", "pytest", __file__, *only_the_attacks, *quietly],
        env={**os.environ, "WEAKENED": "1"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    failed = re.findall(r"^FAILED .*\[(\w+)\]", run.stdout, flags=re.MULTILINE)
    assert sorted(failed) == sorted(ATTACKS), run.stdout + run.stderr
    assert "passed" not in run.stdout


def outcome(verify: Verify, token: str, caplog: pytest.LogCaptureFixture) -> object:
    caplog.clear()
    try:
        return verify(token)
    except TokenInvalid:
        return caplog.messages


@settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(data=st.data())
def test_the_copy_without_holes_is_the_real_verify(
    data: st.DataObject, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    makers = [chosen.token for chosen in ATTACKS.values()]
    token = data.draw(st.sampled_from([lambda world: signed(world.ours, CLAIMS), *makers]))(world)
    if data.draw(st.booleans()):
        place = data.draw(st.integers(0, len(token) - 1))
        token = token[:place] + data.draw(st.characters()) + token[place + 1 :]
    real = partial(verify, keys=world.keys, issuer="approvals", audience="payouts", now=NOW)
    assert outcome(world.weakened(), token, caplog) == outcome(real, token, caplog)


def test_pyjwt_refuses_all_but_one_when_it_is_told_everything(world: World) -> None:
    accepted = set()
    with patch.object(jwt.api_jwt, "datetime", Mock(wraps=datetime, now=lambda tz: NOW)):
        for name, chosen in ATTACKS.items():
            try:
                jwt.decode(
                    chosen.token(world),
                    world.ours.public_key(),
                    algorithms=["EdDSA"],
                    issuer="approvals",
                    audience="payouts",
                    leeway=30,
                    options={"require": ["exp", "aud", "iss", "jti"]},
                )
            except jwt.PyJWTError:
                continue
            accepted.add(name)
    assert accepted == {"expiry_as_text"}
