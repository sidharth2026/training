"""A6.1: a token is trusted only after every check, and refused without telling the caller why."""

import base64
import hashlib
import hmac
import json
import logging
import pickle
import traceback
import tracemalloc
import unicodedata
from collections import OrderedDict, UserDict
from collections.abc import Callable, Iterator
from contextlib import suppress
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from enum import StrEnum
from types import MappingProxyType, TracebackType
from typing import Any
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import jwt
import jwt.api_jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from hypothesis import given, settings
from hypothesis import strategies as st

from training.day05.canonical import NotCanonicalisable, canonical_json
from training.day06.tokens import TokenInvalid, TokenSigner, verify

MODULE = "training.day06.tokens"
MAX_LENGTH = 8192
MAX_INTEGER = 9007199254740991
GROUP_ORDER = 2**252 + 27742317777372353535851937790883648493
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
NOW = datetime(2040, 2, 29, 12, 0, tzinfo=UTC)
THIS_SECOND = int(NOW.timestamp())
SECOND = timedelta(seconds=1)
MICROSECOND = timedelta(microseconds=1)
LEEWAY = timedelta(seconds=30)
LEEWAYS = [timedelta(0), MICROSECOND, SECOND / 10, SECOND * 1.5, LEEWAY, timedelta(hours=2)]

ISSUER = "https://approvals.test"
AUDIENCE = "payments"
KID = "key-4711"
SECRET = bytes(range(101, 133))
KEY = Ed25519PrivateKey.from_private_bytes(SECRET)
OTHER_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
STRANGER = Ed25519PrivateKey.from_private_bytes(bytes(range(33, 65)))
PUBLIC = KEY.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
KEYS = {KID: KEY.public_key(), "key-4712": OTHER_KEY.public_key()}

HEADER: dict[str, Any] = {"alg": "EdDSA", "kid": KID, "typ": "JWT"}
CLAIMS: dict[str, Any] = {
    "iss": ISSUER,
    "aud": AUDIENCE,
    "sub": "zoe-4711",
    "jti": "approval-4711",
    "iat": THIS_SECOND - 60,
    "nbf": THIS_SECOND - 60,
    "exp": THIS_SECOND + 60,
}
ALWAYS = {"iat": 0, "nbf": 0, "exp": MAX_INTEGER}

TOO_LONG = "too long"
NOT_COMPACT = "not a compact token"
BAD_HEADER = "header is not a JSON object"
CRITICAL = "critical extension"
UNKNOWN_KEY = "unknown key id"
BAD_ALGORITHM = "unexpected algorithm"
BAD_SIGNATURE = "signature does not verify"
BAD_PAYLOAD = "payload is not a JSON object"
BAD_ISSUER = "another issuer"
BAD_AUDIENCE = "another audience"
MALFORMED = "malformed claim"
EXPIRED = "expired or without expiry"
TOO_EARLY = "not valid yet"
REASONS = [
    TOO_LONG,
    NOT_COMPACT,
    BAD_HEADER,
    CRITICAL,
    UNKNOWN_KEY,
    BAD_ALGORITHM,
    BAD_SIGNATURE,
    BAD_PAYLOAD,
    BAD_ISSUER,
    BAD_AUDIENCE,
    MALFORMED,
    EXPIRED,
    TOO_EARLY,
]

BASE64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
OTHER_CHARACTERS = "=+/.,~ \t\n\r\0\x7f\u00e9\u0308\u0660\u200b\u212a\uff21\ufeff\ud800\U0001f600"
ANY_CHARACTER = (
    st.sampled_from(BASE64URL)
    | st.sampled_from(OTHER_CHARACTERS)
    | st.characters(exclude_categories=())
)
RECORDS: list[logging.LogRecord] = []


class Recorder(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        RECORDS.append(record)


class ZoneWithoutOffset(tzinfo):
    def utcoffset(self, moment: datetime | None) -> timedelta | None:
        return None

    def dst(self, moment: datetime | None) -> timedelta | None:
        return None

    def tzname(self, moment: datetime | None) -> str | None:
        return None


class Company(StrEnum):
    APPROVALS = ISSUER


@pytest.fixture(scope="module", autouse=True)
def every_log_line_is_recorded() -> Iterator[None]:
    recorder = Recorder()
    everything, ours = logging.getLogger(), logging.getLogger(MODULE)
    levels = everything.level, ours.level
    ours.propagate = False
    for logger in (everything, ours):
        logger.addHandler(recorder)
        logger.setLevel(1)
    yield
    for logger, level in zip((everything, ours), levels, strict=True):
        logger.removeHandler(recorder)
        logger.setLevel(level)
    ours.propagate = True


def segment(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def leniently_decoded(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def as_json(value: Any) -> bytes:
    return value if isinstance(value, bytes) else json.dumps(value).encode("ascii")


def with_signature(signing_input: str, key: Ed25519PrivateKey = KEY) -> str:
    return f"{signing_input}.{segment(key.sign(signing_input.encode('utf-8')))}"


def signed(claims: Any = CLAIMS, header: Any = HEADER, key: Ed25519PrivateKey = KEY) -> str:
    return with_signature(f"{segment(as_json(header))}.{segment(as_json(claims))}", key)


def with_member(value: dict[str, Any], member: bytes) -> bytes:
    return as_json(value)[:-1] + b"," + member + b"}"


def without(name: str) -> dict[str, Any]:
    return {key: value for key, value in CLAIMS.items() if key != name}


def signed_with_length(length: int) -> str:
    for filling in range(3):
        header = HEADER | {"cty": "x" * filling}
        for size in range(length * 3 // 4 - 600, length * 3 // 4):
            payload = CLAIMS | {"note": "x" * size}
            total = len(segment(as_json(header))) + len(segment(as_json(payload))) + 88
            if total == length:
                return signed(payload, header)
    raise AssertionError(length)


def call(token: str, **changes: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "keys": KEYS,
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "now": NOW,
    }
    RECORDS.clear()
    return verify(token, **(arguments | changes))


def accepted(token: str, **changes: Any) -> dict[str, Any]:
    claims = call(token, **changes)
    assert type(claims) is dict
    assert RECORDS == []
    return claims


def refused(token: str, **changes: Any) -> TokenInvalid:
    with pytest.raises(TokenInvalid) as caught:
        call(token, **changes)
    error = caught.value
    assert type(error) is TokenInvalid
    assert str(error) == error.code == "TOKEN_INVALID"
    assert error.__cause__ is None
    assert error.__context__ is None
    return error


def reason(token: str, **changes: Any) -> str:
    refused(token, **changes)
    assert len(RECORDS) == 1
    record = RECORDS[0]
    assert (record.name, record.levelno) == (MODULE, logging.WARNING)
    assert record.exc_info is None
    assert record.stack_info is None
    start, found, rest = record.getMessage().partition("token refused: ")
    assert (start, found) == ("", "token refused: ")
    assert rest in REASONS
    return rest


def decoded_by_pyjwt(token: str, now: datetime = NOW, leeway: timedelta = LEEWAY) -> Any:
    with patch.object(jwt.api_jwt, "datetime", Mock(now=Mock(return_value=now))):
        return jwt.decode(
            token,
            KEY.public_key(),
            algorithms=["EdDSA"],
            issuer=ISSUER,
            audience=AUDIENCE,
            leeway=leeway,
            options={"require": ["exp"]},
        )


def with_types(value: Any) -> Any:
    if type(value) is list:
        return list, [with_types(item) for item in value]
    if type(value) is dict:
        return dict, {key: with_types(member) for key, member in value.items()}
    return type(value), value


def nested(levels: int) -> bytes:
    return b"[" * levels + b"]" * levels


def dots_and_ends(token: str) -> list[int]:
    first, second = (place for place, character in enumerate(token) if character == ".")
    return [0, first - 1, first, first + 1, second - 1, second, second + 1, len(token) - 1]


def replaced(token: str, place: int, character: str) -> str:
    return token[:place] + character + token[place + 1 :]


def inserted(token: str, place: int, character: str) -> str:
    return token[:place] + character + token[place:]


TOKENS_OF_EVERY_SHAPE = [
    signed(CLAIMS | {"note": "????>>>>" + "x" * more}, HEADER | {"cty": "????>>>>" + "x" * more})
    for more in range(3)
]

ONE_THING_WRONG = {
    TOO_LONG: signed_with_length(MAX_LENGTH + 1),
    NOT_COMPACT: signed() + "=",
    BAD_HEADER: signed(header=with_member(HEADER, b'"typ":"JWT"')),
    CRITICAL: signed(header=HEADER | {"crit": ["exp"]}),
    UNKNOWN_KEY: signed(header=HEADER | {"kid": "nobody-4711"}),
    BAD_ALGORITHM: signed(header=HEADER | {"alg": "none"}),
    BAD_SIGNATURE: signed(key=STRANGER),
    BAD_PAYLOAD: signed(CLAIMS | {"rate": float("nan")}),
    BAD_ISSUER: signed(CLAIMS | {"iss": "https://stranger.test"}),
    BAD_AUDIENCE: signed(CLAIMS | {"aud": "refunds"}),
    MALFORMED: signed(CLAIMS | {"jti": ""}),
    EXPIRED: signed(CLAIMS | {"exp": THIS_SECOND - 31}),
    TOO_EARLY: signed(CLAIMS | {"nbf": THIS_SECOND + 31}),
}

NOTHING_RIGHT = {"iss": 1, "aud": 1, "jti": "", "sub": 1, "exp": 0, "nbf": None}
WRONG_FROM_THIS_CHECK_ON = [
    (TOO_LONG, "\u00e9" * (MAX_LENGTH + 1)),
    (NOT_COMPACT, f"{segment(b'[]')}=.{segment(b'[]')}."),
    (NOT_COMPACT, f"{segment(b'[]')}.{segment(b'[]')}=."),
    (NOT_COMPACT, f"{segment(b'[]')}.{segment(b'[]')}.="),
    (NOT_COMPACT, f"{segment(b'[]')}.{segment(b'[]')}"),
    (BAD_HEADER, f"{segment(b'[]')}.{segment(b'[]')}."),
    (BAD_HEADER, signed(b"[]", b'{"crit":[],"crit":[],"kid":"nobody"}', STRANGER)),
    (CRITICAL, signed(b"[]", {"crit": [], "kid": "nobody", "alg": "none"}, STRANGER)),
    (CRITICAL, signed(b"[]", {"b64": False, "kid": "nobody", "alg": "none"}, STRANGER)),
    (UNKNOWN_KEY, signed(b"[]", {"kid": "nobody", "alg": "none"}, STRANGER)),
    (BAD_ALGORITHM, signed(b"[]", {"kid": KID, "alg": "none"}, STRANGER)),
    (BAD_SIGNATURE, signed(b"[]", key=STRANGER)),
    (BAD_SIGNATURE, signed(NOTHING_RIGHT, key=STRANGER)),
    (BAD_PAYLOAD, signed(with_member(NOTHING_RIGHT, b'"iss":1'))),
    (BAD_ISSUER, signed(NOTHING_RIGHT)),
    (BAD_AUDIENCE, signed(NOTHING_RIGHT | {"iss": ISSUER})),
    (MALFORMED, signed(NOTHING_RIGHT | {"iss": ISSUER, "aud": AUDIENCE, "sub": "zoe"})),
    (MALFORMED, signed(NOTHING_RIGHT | {"iss": ISSUER, "aud": AUDIENCE, "jti": "1"})),
    (EXPIRED, signed(CLAIMS | {"exp": 0, "nbf": None})),
    (TOO_EARLY, signed(CLAIMS | {"nbf": None})),
]


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


TEXTS = st.text(st.characters(exclude_categories=("Cs", "Cn")), max_size=6).map(nfc)
VALUES: st.SearchStrategy[Any] = st.recursive(
    st.none() | st.booleans() | st.integers(-MAX_INTEGER, MAX_INTEGER) | TEXTS,
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(TEXTS, inner, max_size=3),
    max_leaves=8,
)
MORE_CLAIMS = st.dictionaries(TEXTS, VALUES, max_size=3)


@settings(deadline=None)
@given(more=MORE_CLAIMS)
def test_pyjwt_accepts_our_token(more: dict[str, Any]) -> None:
    claims = more | CLAIMS
    token = TokenSigner(KEY, KID).sign(claims)
    assert type(token) is str
    assert token == signed(canonical_json(claims), canonical_json(HEADER))
    assert jwt.get_unverified_header(token) == HEADER
    assert with_types(decoded_by_pyjwt(token)) == with_types(claims)
    assert with_types(accepted(token)) == with_types(claims)


@settings(deadline=None)
@given(more=MORE_CLAIMS)
def test_we_accept_a_token_of_pyjwt(more: dict[str, Any]) -> None:
    claims = more | CLAIMS
    token = jwt.encode(claims, KEY, algorithm="EdDSA", headers={"kid": KID, "cty": "x"})
    assert with_types(accepted(token)) == with_types(claims)


def test_any_changed_character_is_refused() -> None:
    for token in TOKENS_OF_EVERY_SHAPE:
        accepted(token)
        for place in dots_and_ends(token):
            for character in BASE64URL + OTHER_CHARACTERS:
                if character != token[place]:
                    reason(replaced(token, place, character))

    token = signed()
    accepted(token)
    for place, original in enumerate(token):
        neighbours = {chr(ord(original) ^ 1 << bit) for bit in range(7)}
        for character in (neighbours | set("A_.=\n\u00e9\ud800")) - {original}:
            reason(replaced(token, place, character))

    @settings(max_examples=2000, deadline=None)
    @given(token=st.sampled_from(TOKENS_OF_EVERY_SHAPE), data=st.data())
    def check(token: str, data: st.DataObject) -> None:
        anywhere = st.integers(0, len(token) - 1)
        place = data.draw(st.sampled_from(dots_and_ends(token)) | anywhere)
        others = ANY_CHARACTER.filter(lambda character: character != token[place])
        reason(replaced(token, place, data.draw(others)))

    check()


def test_any_inserted_or_removed_character_is_refused() -> None:
    for token in TOKENS_OF_EVERY_SHAPE:
        accepted(token)
        for place in range(len(token)):
            reason(replaced(token, place, ""))
            reason(token[:place])
        for place in (*dots_and_ends(token), len(token)):
            for character in BASE64URL + OTHER_CHARACTERS:
                reason(inserted(token, place, character))

    @settings(max_examples=1000, deadline=None)
    @given(token=st.sampled_from(TOKENS_OF_EVERY_SHAPE), data=st.data())
    def check(token: str, data: st.DataObject) -> None:
        place = data.draw(st.integers(0, len(token)))
        reason(inserted(token, place, data.draw(st.text(ANY_CHARACTER, min_size=1, max_size=5))))

    check()


def other_spellings(text: str) -> list[str]:
    decoded = leniently_decoded(text)
    spare_bits = [
        text[:-1] + character
        for character in BASE64URL
        if character != text[-1] and leniently_decoded(text[:-1] + character) == decoded
    ]
    assert len(spare_bits) == {0: 0, 2: 15, 3: 3}[len(text) % 4]
    padded = text + "=" * (-len(text) % 4)
    spaced = [f" {text}", f"{text} ", f"{text}\n", f"{text[:4]}\n{text[4:]}", f"{text}\0"]
    standard = text.replace("-", "+").replace("_", "/")
    several = [padded, f"{text}=", f"{text}==", f"{text}====", *spare_bits, *spaced, standard]
    return [spelling for spelling in several if spelling != text]


def test_a_token_has_one_spelling() -> None:
    for token in TOKENS_OF_EVERY_SHAPE:
        accepted(token)
        header, payload, signature = token.split(".")
        assert not {"-", "_"} - set(header)
        assert not {"-", "_"} - set(payload)
        for spelling in other_spellings(header):
            assert reason(f"{spelling}.{payload}.{signature}") == NOT_COMPACT
            assert reason(with_signature(f"{spelling}.{payload}")) == NOT_COMPACT
        for spelling in other_spellings(payload):
            assert reason(f"{header}.{spelling}.{signature}") == NOT_COMPACT
            assert reason(with_signature(f"{header}.{spelling}")) == NOT_COMPACT
        for spelling in other_spellings(signature):
            assert reason(f"{header}.{payload}.{spelling}") == NOT_COMPACT
        for spelling in (f"{token}.", f".{token}", f"{token}.{signature}", f"Bearer {token}"):
            assert reason(spelling) == NOT_COMPACT

        raw = leniently_decoded(signature)
        shifted = int.from_bytes(raw[32:], "little") + GROUP_ORDER
        second_signature = segment(raw[:32] + shifted.to_bytes(32, "little"))
        assert reason(f"{header}.{payload}.{second_signature}") == BAD_SIGNATURE


ODD_VALUES = [
    *(b"null", b"true", b"false", b"0", b"-1", b"1", b"1.5", b"1.0", b"1e999", b"NaN"),
    *(b'""', b'"\\ud800"', b'"\\u0000"', b'"e\xcc\x81"', b'"\xff"', b'"1"', b'"EdDSA"'),
    *(b"[]", b"{}", b'["b64"]', b'["exp"]', b'["payments"]', b'{"a":1,"a":2}'),
    *(b"9007199254740991", b"9007199254740992", b"1" * 400, b"1" * 4400, nested(63), nested(64)),
    *(nested(1500), as_json(KID), as_json(ISSUER), as_json(AUDIENCE)),
]


def changes_of(names: list[str]) -> st.SearchStrategy[dict[str, Any]]:
    odd = st.dictionaries(st.sampled_from(names), st.sampled_from(ODD_VALUES), max_size=2)
    gone = st.sampled_from(names).map(lambda name: {name: None})
    return st.sampled_from([{}, {}]) | odd | gone


def one_in(share: int, *spoilt: bytes) -> st.SearchStrategy[bytes]:
    return st.sampled_from([b""] * (share - 1) * len(spoilt) + [*spoilt])


HEADER_NAMES = ["alg", "kid", "typ", "crit", "b64", "jwk", "cty", "x5u", "enc"]
HEADER_CHANGES = changes_of(HEADER_NAMES)
CLAIM_CHANGES = changes_of(["iss", "aud", "sub", "jti", "exp", "nbf", "iat", "crit", "b64", "note"])
AROUND = st.tuples(one_in(20, b" ", b"\xef\xbb\xbf"), one_in(20, b"\n", b"x"))
SPOILT_JSON = st.tuples(HEADER_CHANGES, AROUND, CLAIM_CHANGES, AROUND)
TIMES = st.datetimes(datetime(1970, 1, 2), datetime(2199, 12, 30), timezones=st.just(UTC))
SECONDS_LEFT = st.sampled_from([1, 1, 1, 1, 2, 1000, 0])
SECONDS_PAST = st.sampled_from([0, 0, 0, 0, -1, -1000, 1])
LIMITS = st.tuples(
    TIMES | TIMES.map(lambda moment: moment.replace(microsecond=0)),
    st.sampled_from(LEEWAYS) | st.timedeltas(timedelta(0), timedelta(days=1)),
    st.tuples(SECONDS_LEFT, SECONDS_PAST, SECONDS_PAST),
)


def spoilt(value: dict[str, Any], changes: dict[str, Any], around: tuple[bytes, bytes]) -> bytes:
    members = {name: as_json(member) for name, member in value.items()} | changes
    written = [as_json(name) + b":" + text for name, text in members.items() if text is not None]
    return around[0] + b"{" + b",".join(written) + b"}" + around[1]


def test_whatever_we_accept_pyjwt_accepts() -> None:
    verdicts: list[bool] = []

    @settings(max_examples=2000, deadline=None)
    @given(limits=LIMITS, json_parts=SPOILT_JSON)
    def check(limits: tuple[Any, ...], json_parts: tuple[Any, ...]) -> None:
        now, leeway, (left, begun, issued) = limits
        times = {
            "exp": (now - leeway - EPOCH) // SECOND + left,
            "nbf": (now + leeway - EPOCH) // SECOND + begun,
            "iat": (now + leeway - EPOCH) // SECOND + issued,
        }
        header = spoilt(HEADER, *json_parts[:2])
        token = signed(spoilt(CLAIMS | times, *json_parts[2:]), header)
        try:
            claims = call(token, now=now, leeway=leeway)
        except TokenInvalid:
            verdicts.append(False)
        else:
            verdicts.append(True)
            assert with_types(decoded_by_pyjwt(token, now, leeway)) == with_types(claims)

    check()
    assert len(verdicts) // 5 < sum(verdicts) < len(verdicts) * 4 // 5


def test_strange_text_is_refused_and_nothing_else_is_raised() -> None:
    deep = [
        *(b"[" * 5600, nested(2800), b'{"a":' * 1100, b'{"":' * 1100 + b"1" + b"}" * 1100),
        *(b'{"a":' + b"1" * 5000 + b"}", b"", b"{", b"\xff"),
    ]
    for data in deep:
        assert reason(f"{segment(data)}.{segment(b'{}')}.") == BAD_HEADER
        assert reason(signed(data)) == BAD_PAYLOAD
        assert reason(signed(with_member(CLAIMS, b'"note":' + (data or b"?")))) == BAD_PAYLOAD
    for text in (
        "",
        ".",
        "a",
        "...",
        "a.b.c",
        "\u00e9.\u00e9.\u00e9",
        "\ud800",
        "\0",
        " ",
        "=.=.=",
    ):
        assert reason(text) == NOT_COMPACT
    assert reason("..") == BAD_HEADER
    assert reason(f"{segment(b'[' * 200_000)}.{segment(b'{}')}.") == TOO_LONG
    assert reason("." * 1_000_000) == TOO_LONG
    assert reason("\U0001f600" * MAX_LENGTH) == NOT_COMPACT
    for size in (0, 1, 32, 63, 65, 128, 1000):
        signing_input = signed().rpartition(".")[0]
        assert reason(f"{signing_input}.{segment(b'x' * size)}") == BAD_SIGNATURE

    strange_json = st.dictionaries(st.sampled_from(HEADER_NAMES) | TEXTS, VALUES, max_size=4)
    shapes = st.lists(st.binary(max_size=40).map(segment), min_size=3, max_size=3).map(".".join)

    @settings(max_examples=1000, deadline=None)
    @given(text=st.text(ANY_CHARACTER, max_size=40) | shapes)
    def check_text(text: str) -> None:
        reason(text)

    @settings(max_examples=500, deadline=None)
    @given(header=strange_json, payload=st.binary(max_size=40), known=st.booleans())
    def check_json(header: dict[str, Any], payload: bytes, known: bool) -> None:
        reason(signed(payload, header | HEADER if known else header))
        reason(signed(header))

    check_text()
    check_json()


def test_a_token_that_is_too_long_is_never_decoded() -> None:
    longest = signed_with_length(MAX_LENGTH)
    one_more = signed_with_length(MAX_LENGTH + 1)
    assert (len(longest), len(one_more)) == (8192, 8193)
    accepted(longest)
    assert reason(one_more) == TOO_LONG
    assert reason("\u00e9" * 8192) == NOT_COMPACT
    for character in ("A", ".", "\u00e9", "\ud800"):
        assert reason(character * 8193) == TOO_LONG

    enormous = "eyJh." * 2**22
    tracemalloc.start()
    try:
        assert reason(enormous) == TOO_LONG
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < len(enormous) / 20


@pytest.mark.parametrize(
    "algorithm",
    [
        *("none", "None", "", "HS256", "RS256", "ES256", "Ed25519", "Ed448", "eddsa", "EdDSA "),
        *(None, True, 0, ["EdDSA"], {"EdDSA": 1}),
    ],
    ids=repr,
)
def test_the_key_decides_the_algorithm(algorithm: Any) -> None:
    header = HEADER | {"alg": algorithm}
    signing_input = f"{segment(as_json(header))}.{segment(as_json(CLAIMS))}"
    pem = KEY.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    secrets = [PUBLIC, pem, b""]
    shared = [hmac.digest(key, signing_input.encode(), hashlib.sha256) for key in secrets]
    for signature in (KEY.sign(signing_input.encode()), b"", *shared):
        assert reason(f"{signing_input}.{segment(signature)}") == BAD_ALGORITHM

    without_algorithm = {"kid": KID, "typ": "JWT"}
    assert reason(signed(header=without_algorithm)) == BAD_ALGORITHM
    trusted_input = signed().rpartition(".")[0]
    for key in secrets:
        signature = hmac.digest(key, trusted_input.encode(), hashlib.sha256)
        assert reason(f"{trusted_input}.{segment(signature)}") == BAD_SIGNATURE


def test_a_key_inside_the_token_is_ignored() -> None:
    public = STRANGER.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    pem = STRANGER.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    for kid in (KID, "stranger"):
        key = {"kty": "OKP", "crv": "Ed25519", "x": segment(public), "kid": kid, "alg": "EdDSA"}
        inside: dict[str, Any] = {
            "jwk": key,
            "jwks": {"keys": [key]},
            "jku": "https://stranger.test/keys",
            "x5u": "https://stranger.test/certificate",
            "x5c": [pem.decode()],
            "key": segment(public),
        }
        assert accepted(signed(header=HEADER | inside)) == CLAIMS
        for name, value in inside.items():
            header = {"alg": "EdDSA", name: value}
            assert reason(signed(header=header | {"kid": KID}, key=STRANGER)) == BAD_SIGNATURE
            assert reason(signed(header=header | {"kid": "stranger"}, key=STRANGER)) == UNKNOWN_KEY
            assert reason(signed(header=header, key=STRANGER)) == UNKNOWN_KEY


def test_other_members_of_the_header_are_ignored() -> None:
    needed = {"alg": "EdDSA", "kid": KID}
    values: list[Any] = ["JWT", "jwt", "at+jwt", "", None, 0, True, [], {}]
    others = ["typ", "cty", "jwk", "enc", "zip", "iss", "exp", "Crit", "B64", ""]
    for header in (needed, *(needed | {name: value} for name in others for value in values)):
        assert accepted(signed(header=header)) == CLAIMS


def test_the_key_is_the_one_that_the_kid_names() -> None:
    second = HEADER | {"kid": "key-4712"}
    assert accepted(signed(header=second, key=OTHER_KEY)) == CLAIMS
    assert reason(signed(header=second, key=KEY)) == BAD_SIGNATURE
    assert reason(signed(key=OTHER_KEY)) == BAD_SIGNATURE
    assert reason(signed(), keys={}) == UNKNOWN_KEY
    assert accepted(signed(), keys=MappingProxyType(KEYS)) == CLAIMS
    names = ["1", "1.0", "True", "true", "None", "null", "[]", "{}", "['key-4711']", ""]
    keys = {name: KEY.public_key() for name in names}
    kids: list[Any] = [1, True, None, [], {}, [KID], {KID: KID}, "KEY-4711", "key-4711 ", "key"]
    for kid in kids:
        assert reason(signed(header=HEADER | {"kid": kid}), keys=KEYS | keys) == UNKNOWN_KEY
    assert reason(signed(header={"alg": "EdDSA"}), keys=KEYS | keys) == UNKNOWN_KEY


@pytest.mark.parametrize("name", ["crit", "b64"])
@pytest.mark.parametrize(
    "value", [["exp"], ["b64"], [], None, False, True, 0, "", "exp", {}], ids=repr
)
def test_a_critical_extension_is_refused(name: str, value: Any) -> None:
    assert reason(signed(header=HEADER | {name: value})) == CRITICAL
    assert reason(signed(header=HEADER | {"exp": 1, "crit": ["exp"], name: value})) == CRITICAL
    assert accepted(signed(CLAIMS | {name: value})) == CLAIMS | {name: value}


def test_the_signature_is_checked_before_a_claim_is_read() -> None:
    payloads: list[Any] = [
        *(b"", b"[]", b"{", b"\xff", b"[" * 5600, b"{}", CLAIMS, NOTHING_RIGHT),
        *(CLAIMS | {"rate": 1.5}, CLAIMS | {"iss": "x"}, CLAIMS | {"aud": "x"}),
        *(CLAIMS | {"jti": 1}, CLAIMS | {"exp": 0}, CLAIMS | {"nbf": MAX_INTEGER}),
    ]
    trusted_signature = signed().rpartition(".")[2]
    for payload in payloads:
        forged = signed(payload, key=STRANGER)
        assert reason(forged) == BAD_SIGNATURE
        assert reason(forged.rpartition(".")[0] + ".") == BAD_SIGNATURE
        if payload is not CLAIMS:
            assert reason(f"{forged.rpartition('.')[0]}.{trusted_signature}") == BAD_SIGNATURE


@pytest.mark.parametrize(
    ("claim", "argument", "expected"),
    [("iss", "issuer", BAD_ISSUER), ("aud", "audience", BAD_AUDIENCE)],
)
def test_the_issuer_and_the_audience_must_match(claim: str, argument: str, expected: str) -> None:
    right = CLAIMS[claim]
    wrong: list[Any] = [
        *("", "x", right.upper(), f"{right} ", f" {right}", f"{right}\0", right[:-1], f"{right}/"),
        *(None, True, 0, 1, [right], [right, "x"], [], {}, {right: right}),
    ]
    for value in wrong:
        assert reason(signed(CLAIMS | {claim: value})) == expected
        if isinstance(value, str) and value:
            assert reason(signed(), **{argument: value}) == expected
            changed = CLAIMS | {claim: value}
            assert accepted(signed(changed), **{argument: value}) == changed
    assert reason(signed(without(claim))) == expected
    assert reason(signed(CLAIMS | {"iss": AUDIENCE, "aud": ISSUER})) == BAD_ISSUER
    assert reason(signed(CLAIMS | {claim: "\u00e9"}), **{argument: "e\u0301"}) == expected


AMSTERDAM = ZoneInfo("Europe/Amsterdam")
CLOCK_CHANGES = [datetime(2040, 3, 25, 1, tzinfo=UTC), datetime(2040, 10, 28, 1, tzinfo=UTC)]
MOMENTS = [NOW, *(change + SECOND * away for change in CLOCK_CHANGES for away in (-20, 0, 20))]
everywhere = pytest.mark.parametrize("zone", [UTC, timezone(timedelta(hours=-11.5)), AMSTERDAM])
any_leeway = pytest.mark.parametrize("leeway", LEEWAYS, ids=str)


@everywhere
@any_leeway
def test_a_token_expires_at_the_exact_second(leeway: timedelta, zone: tzinfo) -> None:
    for moment in MOMENTS:
        claims = CLAIMS | ALWAYS | {"exp": int(moment.timestamp())}
        token = signed(claims)
        limit = moment + leeway
        for early in (MICROSECOND, SECOND, timedelta(hours=3)):
            now = (limit - early).astimezone(zone)
            assert accepted(token, now=now, leeway=leeway) == claims
            assert decoded_by_pyjwt(token, now, leeway) == claims
        for late in (timedelta(0), MICROSECOND, SECOND, timedelta(hours=1), timedelta(days=9999)):
            now = (limit + late).astimezone(zone)
            assert reason(token, now=now, leeway=leeway) == EXPIRED
            with pytest.raises(jwt.ExpiredSignatureError):
                decoded_by_pyjwt(token, now, leeway)
        if leeway == LEEWAY:
            assert accepted(token, now=(limit - MICROSECOND).astimezone(zone)) == claims
            assert reason(token, now=limit.astimezone(zone)) == EXPIRED


@everywhere
@any_leeway
@pytest.mark.parametrize("claim", ["nbf", "iat"])
def test_a_token_is_not_accepted_before_its_time(
    claim: str, leeway: timedelta, zone: tzinfo
) -> None:
    for moment in MOMENTS:
        claims = CLAIMS | ALWAYS | {claim: int(moment.timestamp())}
        token = signed(claims)
        limit = moment - leeway
        for late in (timedelta(0), MICROSECOND, SECOND, timedelta(hours=3)):
            now = (limit + late).astimezone(zone)
            assert accepted(token, now=now, leeway=leeway) == claims
            assert decoded_by_pyjwt(token, now, leeway) == claims
        for early in (MICROSECOND, SECOND, timedelta(hours=1), timedelta(days=9999)):
            now = (limit - early).astimezone(zone)
            assert reason(token, now=now, leeway=leeway) == TOO_EARLY
            with pytest.raises(jwt.ImmatureSignatureError):
                decoded_by_pyjwt(token, now, leeway)
        if leeway == LEEWAY:
            assert accepted(token, now=limit.astimezone(zone)) == claims
            assert reason(token, now=(limit - MICROSECOND).astimezone(zone)) == TOO_EARLY


def test_times_far_away_are_compared_too() -> None:
    assert accepted(signed(CLAIMS | ALWAYS)) == CLAIMS | ALWAYS
    long_ago = CLAIMS | {"nbf": -MAX_INTEGER, "iat": -MAX_INTEGER}
    assert accepted(signed(long_ago)) == long_ago
    for name in ("nbf", "iat"):
        assert accepted(signed(without(name))) == without(name)
        assert reason(signed(CLAIMS | {name: MAX_INTEGER})) == TOO_EARLY
    for second in (0, -1, -MAX_INTEGER):
        assert reason(signed(CLAIMS | {"exp": second})) == EXPIRED


NOT_A_TEXT: list[Any] = [None, True, False, 0, 1, [], ["x"], {}, {"x": "x"}]
NOT_AN_INTEGER: list[Any] = [None, True, False, "", str(THIS_SECOND), [THIS_SECOND], {}]


@pytest.mark.parametrize(
    ("claim", "values", "expected"),
    [
        ("jti", ["", *NOT_A_TEXT], MALFORMED),
        ("sub", NOT_A_TEXT, MALFORMED),
        ("exp", NOT_AN_INTEGER, EXPIRED),
        ("nbf", NOT_AN_INTEGER, TOO_EARLY),
        ("iat", NOT_AN_INTEGER, TOO_EARLY),
    ],
)
def test_malformed_claims_are_refused(claim: str, values: list[Any], expected: str) -> None:
    for value in values:
        assert reason(signed(CLAIMS | {claim: value})) == expected
        assert reason(signed(CLAIMS | {claim: value}), leeway=timedelta(days=36500)) == expected
    if claim in ("jti", "exp"):
        assert reason(signed(without(claim))) == expected
    else:
        assert accepted(signed(without(claim))) == without(claim)
    if claim == "sub":
        assert accepted(signed(CLAIMS | {"sub": ""})) == CLAIMS | {"sub": ""}


@pytest.mark.parametrize(
    "member",
    [
        b'"note":1,"note":1',
        b'"note":1,"note":2',
        b'"note":1,"typ":2,"note":null',
        b'"note":1,"n\\u006fte":1',
        b'"":1,"":1',
        b'"note":{"a":1,"a":1}',
        b'"note":[0,[{"a":{"b":[],"b":[]}}]]',
        b'"\xc3\xab":1,"\\u00eb":1',
    ],
)
def test_a_member_that_is_there_twice_is_refused(member: bytes) -> None:
    assert reason(signed(with_member(CLAIMS, member))) == BAD_PAYLOAD
    assert reason(signed(header=with_member(HEADER, member))) == BAD_HEADER
    for name, value in CLAIMS.items():
        again = as_json({name: value})[1:-1]
        assert reason(signed(with_member(CLAIMS, again))) == BAD_PAYLOAD
    for name, text in HEADER.items():
        again = as_json({name: text})[1:-1]
        assert reason(signed(header=with_member(HEADER, again))) == BAD_HEADER
    several = {"a": {"a": [{"a": 1}, {"a": 1}]}, "A": 1}
    assert accepted(signed(CLAIMS | several, HEADER | several)) == CLAIMS | several


@pytest.mark.parametrize(
    "value",
    [
        *(b"NaN", b"Infinity", b"-Infinity", b"1e999", b"-1e999", b"1.5", b"1.0", b"1e2", b"0.0"),
        *(b"9007199254740992", b"-9007199254740992", b"1" * 400, b"1" * 4300, b"1" * 4301),
        *(b"01", b"+1", b"0x1", b".5", b"1.", b"True", b"undefined", b"'a'", b"[1,]", b"/**/1"),
        *(b'"\\ud800"', b'"\\ude00\\ud83d"', b'{"\\ud800":1}', b'"\xed\xa0\x80"', b'"\xff"'),
        *(b'"\xc0\x80"', b'"a\nb"', b'"\0"', b'"\\x41"', b'"Zoe\xcc\x88"', b'{"Zoe\\u0308":1}'),
        *(b'"\\u0378"', b'"\\uffff"', b'[[{"a":1.5}]]', nested(64), nested(65), nested(2000)),
    ],
    ids=lambda value: ascii(value)[2:22],
)
def test_json_that_only_some_libraries_accept_is_refused(value: bytes) -> None:
    member = b'"note":' + value
    assert reason(signed(with_member(CLAIMS, member))) == BAD_PAYLOAD
    assert reason(signed(header=with_member(HEADER, member))) == BAD_HEADER


@pytest.mark.parametrize(
    "spoil",
    [
        lambda text: text.encode("utf-8-sig"),
        lambda text: text.encode("utf-16"),
        lambda text: text.encode("utf-16-le"),
        lambda text: text.encode("utf-16-be"),
        lambda text: text.encode("utf-32"),
        lambda text: text.encode("utf-32-be"),
        lambda text: (text[:-1] + ',"note":"\u00eb"}').encode("latin-1"),
        lambda text: f"[{text}]".encode(),
        lambda text: json.dumps(text).encode(),
        lambda text: (text + text).encode(),
        lambda text: (text + "x").encode(),
        lambda text: (text + "\0").encode(),
        lambda text: text[:-1].encode(),
        lambda text: b"",
        lambda text: b" ",
        lambda text: b"null",
        lambda text: b"true",
        lambda text: b"0",
        lambda text: b"[]",
    ],
)
def test_what_is_not_an_object_in_utf_8_is_refused(spoil: Callable[[str], bytes]) -> None:
    assert reason(signed(spoil(json.dumps(CLAIMS)))) == BAD_PAYLOAD
    assert reason(signed(header=spoil(json.dumps(HEADER)))) == BAD_HEADER


def test_json_at_the_limits_is_accepted() -> None:
    values: list[Any] = [
        *(MAX_INTEGER, -MAX_INTEGER, 0, None, True, "", "\0", "\U0001f600", "Zo\u00eb", "\ufeff"),
        *(json.loads(nested(63)), {"": []}),
    ]
    styles: list[Any] = [{}, {"ensure_ascii": False, "separators": (" ,\n", "\t: ")}]
    for value in values:
        claims = CLAIMS | {"note": value}
        for style in styles:
            header = json.dumps(HEADER | {"note": value}, **style).encode()
            token = signed(json.dumps(claims, **style).encode(), header)
            assert with_types(accepted(token)) == with_types(claims)
    assert reason(signed(CLAIMS | {"exp": 1.5})) == BAD_PAYLOAD


def frames_of_the_module(error: TokenInvalid) -> list[TracebackType]:
    found = []
    step = error.__traceback__
    while step is not None:
        if step.tb_frame.f_globals.get("__name__") == MODULE:
            found.append(step)
        step = step.tb_next
    return found


def test_every_refusal_looks_the_same_to_the_caller() -> None:
    assert list(ONE_THING_WRONG) == REASONS
    appearances = set()
    for why, token in [*ONE_THING_WRONG.items(), *WRONG_FROM_THIS_CHECK_ON]:
        error = refused(token)
        shown = "".join(traceback.format_exception(error))
        appearances.add((shown, repr(error), repr(error.args), repr(vars(error))))
        parts = [part for part in token.split(".") if len(part) > 4]
        raw = [repr(leniently_decoded(part))[2:-1] for part in parts if part.isascii()]
        secrets = [why, *parts, *raw, "4711'", "zoe-4711", "approval-4711", "nobody", "stranger"]
        frames = frames_of_the_module(error)
        assert frames
        for step in frames:
            for name, value in step.tb_frame.f_locals.items():
                if name == "keys" or value is KEYS:
                    continue
                kept = repr([value, getattr(value, "__dict__", None)])
                assert not [secret for secret in secrets if secret in kept], name
    assert len(appearances) == 1


@pytest.mark.parametrize(
    ("expected", "token"),
    [*ONE_THING_WRONG.items(), *WRONG_FROM_THIS_CHECK_ON],
    ids=lambda value: value if value in REASONS else "",
)
def test_the_log_names_the_check_that_failed(expected: str, token: str) -> None:
    assert reason(token) == expected
    assert RECORDS[0].getMessage() == f"token refused: {expected}"


HOUSEKEEPING = dict.fromkeys(["created", "msecs", "relativeCreated", "thread", "process", "lineno"])


def test_the_log_never_shows_a_token(capfd: pytest.CaptureFixture[str]) -> None:
    accepted(signed())
    injected = "4711\ntoken accepted: 4711 %s %(name)s {0}"
    tokens = [
        *ONE_THING_WRONG.values(),
        *(token for _, token in WRONG_FROM_THIS_CHECK_ON),
        *(signed(header=HEADER | {name: injected}) for name in ("kid", "alg", "crit")),
        *(signed(CLAIMS | {name: injected}) for name in ("iss", "aud", "exp", "nbf")),
        *(signed(b'{"4711":', HEADER), signed(b'{"4711":"\xff"}'), signed(header=b'{"4711":')),
        *(injected, f"{injected}.4711.4711", replaced(signed(), 9, "\u00e9")),
    ]
    for token in tokens:
        reason(token)
        logged = repr([vars(record) | HOUSEKEEPING for record in RECORDS])
        pieces = {token[place : place + 8] for place in range(min(len(token), 9000) - 7)}
        assert not [piece for piece in pieces if piece in logged]
        for secret in ("4711", "zoe", "nobody", "stranger", "refunds", ISSUER, AUDIENCE):
            assert secret not in logged
    assert capfd.readouterr() == ("", "")


CLAIMS_THAT_VERIFY_REFUSES: list[dict[str, Any]] = [
    *(without(name) for name in ("iss", "aud", "jti", "exp")),
    *(CLAIMS | {name: ""} for name in ("iss", "aud", "jti")),
    *(CLAIMS | {name: bad} for name in ("iss", "aud", "jti", "sub") for bad in NOT_A_TEXT),
    *(CLAIMS | {name: bad} for name in ("exp", "nbf", "iat") for bad in NOT_AN_INTEGER),
    {},
]
CLAIMS_WITHOUT_CANONICAL_FORM: list[dict[Any, Any]] = [
    *(CLAIMS | {"exp": bad} for bad in (1.5, 1.0, float("nan"), MAX_INTEGER + 1, NOW)),
    *(CLAIMS | {"iss": bad} for bad in (b"x", Company.APPROVALS, "Zoe\u0308", "\ud800")),
    *(CLAIMS | {"aud": (AUDIENCE,)}, CLAIMS | {"note": [{"a": [1.5]}]}, CLAIMS | {1: 1}),
    *(CLAIMS | {"note": OrderedDict(a=1)}, CLAIMS | {"\u0378": 1}, without("iss") | {"x": 1.5}),
    *({"x": {1}}, CLAIMS | {"jti": "", "x": 1.5}, CLAIMS | {"note": json.loads(nested(64))}),
]
ODD_CLAIMS: st.SearchStrategy[Any] = st.sampled_from(
    [
        *(None, True, 0, 1.5, 2.0, "", "x", "Zoe\u0308", "\ud800", [], ["x"], {}, float("inf")),
        *(THIS_SECOND, THIS_SECOND + 100, -5, MAX_INTEGER, MAX_INTEGER + 1, ISSUER, AUDIENCE),
    ]
)


def test_the_signer_refuses_what_verify_would_refuse() -> None:
    signer = TokenSigner(KEY, KID)
    for claims in CLAIMS_THAT_VERIFY_REFUSES:
        reason(signed(claims))
        with pytest.raises(ValueError):
            signer.sign(claims)
    for claims in CLAIMS_WITHOUT_CANONICAL_FORM:
        with pytest.raises(NotCanonicalisable):
            signer.sign(claims)

    for changes in ({"exp": 0}, {"nbf": THIS_SECOND + 90}, {"iat": MAX_INTEGER}, {"exp": -1}):
        claims = CLAIMS | changes
        assert signer.sign(claims) == signed(canonical_json(claims), canonical_json(HEADER))

    @settings(max_examples=500, deadline=None)
    @given(changes=st.dictionaries(st.sampled_from([*CLAIMS, "note"]), ODD_CLAIMS, max_size=2))
    def check(changes: dict[str, Any]) -> None:
        claims = CLAIMS | {"exp": MAX_INTEGER} | changes
        names = {}
        for name, claim in (("issuer", "iss"), ("audience", "aud")):
            if type(claims[claim]) is str and claims[claim]:
                names[name] = claims[claim]
        endless = timedelta(days=36500)
        in_time = all(
            type(claims[name]) is not int or claims[name] < THIS_SECOND + 10**9
            for name in ("nbf", "iat")
        )
        token = None
        with suppress(ValueError, TypeError):
            token = signer.sign(claims)
        if token is None:
            reason(signed(claims), leeway=endless, **names)
        elif in_time:
            assert accepted(token, leeway=endless, **names) == claims

    check()


def test_the_signer_never_makes_a_token_that_is_too_long() -> None:
    lengths = set()
    for kid in ("k", "kk", "kkk"):
        signer = TokenSigner(KEY, kid)
        for size in range(5700, 5900):
            claims = CLAIMS | {"note": "x" * size}
            header = canonical_json(HEADER | {"kid": kid})
            expected = signed(canonical_json(claims), header)
            if abs(len(expected) - MAX_LENGTH) > 3:
                continue
            lengths.add(len(expected))
            if len(expected) <= MAX_LENGTH:
                assert signer.sign(claims) == expected
                assert accepted(expected, keys={kid: KEY.public_key()}) == claims
            else:
                with pytest.raises(ValueError):
                    signer.sign(claims)
    assert {MAX_LENGTH, MAX_LENGTH + 1} <= lengths


def test_the_signer_takes_any_mapping_and_leaves_it_as_it_is() -> None:
    signer = TokenSigner(KEY, KID)
    plain = dict(reversed(without("iat").items()))
    expected = signed(canonical_json(plain), canonical_json(HEADER))
    for claims in (MappingProxyType(plain), OrderedDict(plain), UserDict(plain), plain):
        before = list(claims.items())
        assert signer.sign(claims) == expected
        assert list(claims.items()) == before


def test_the_signer_refuses_a_kid_that_no_token_can_carry() -> None:
    with pytest.raises(ValueError):
        TokenSigner(KEY, "")
    for kid in ("Zoe\u0308", "\ud800", "\u0378"):
        with pytest.raises(NotCanonicalisable):
            TokenSigner(KEY, kid)
    signer = TokenSigner(KEY, "Zo\u00eb \U0001f600")
    keys = {"Zo\u00eb \U0001f600": KEY.public_key()}
    assert accepted(signer.sign(CLAIMS), keys=keys) == CLAIMS


def test_the_signer_never_shows_its_key() -> None:
    signer = TokenSigner(KEY, KID)
    der = KEY.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    pem = KEY.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    spellings = [
        *(repr(SECRET)[2:-1], SECRET.hex(), SECRET.hex(" "), SECRET.decode("latin-1")),
        *(base64.b64encode(SECRET).decode(), segment(SECRET), base64.b64encode(der).decode()),
        *(der.hex(), pem.splitlines()[1], str(list(SECRET))[1:-1]),
        *(str(int.from_bytes(SECRET, "big")), str(int.from_bytes(SECRET, "little"))),
    ]
    for shown in (repr(signer), str(signer), f"{signer}", ascii(signer), repr([signer])):
        assert not [spelling for spelling in spellings if spelling.lower() in shown.lower()]
    for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
        for value in (signer, [signer]):
            with pytest.raises(TypeError):
                pickle.dumps(value, protocol)


def check_that_it_is_a_mistake_of_the_caller(**mistake: Any) -> None:
    for token in (signed(), *ONE_THING_WRONG.values(), "", "\u00e9"):
        with pytest.raises(ValueError):
            call(token, **mistake)
        assert RECORDS == []


def test_a_time_without_a_zone_is_a_mistake_of_the_caller() -> None:
    check_that_it_is_a_mistake_of_the_caller(now=NOW.replace(tzinfo=None))
    check_that_it_is_a_mistake_of_the_caller(now=NOW.replace(tzinfo=ZoneWithoutOffset()))


def test_a_negative_leeway_and_an_empty_name_are_mistakes_of_the_caller() -> None:
    check_that_it_is_a_mistake_of_the_caller(leeway=-MICROSECOND)
    check_that_it_is_a_mistake_of_the_caller(leeway=-LEEWAY)
    check_that_it_is_a_mistake_of_the_caller(issuer="")
    check_that_it_is_a_mistake_of_the_caller(audience="")
