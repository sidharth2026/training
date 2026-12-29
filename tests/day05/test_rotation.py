"""A5.6: tests of keys that count for a period, and of the change from one key to the next."""

import dataclasses
import json
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from training.day02.transactions import Conn
from training.day05 import school
from training.day05.anchors import (
    PURPOSE,
    Anchor,
    AnchorRejected,
    AnchorRun,
    Checked,
    Signer,
    anchor_all,
    anchors_in,
    check_all,
    public_keys_from_environment,
    signer_from_environment,
)
from training.day05.canonical import JsonValue
from training.day05.register import ChainBroken, append, hash_entry, verify
from training.day05.roots import ReceiptRejected, anchor_together, verify_with_receipts
from training.day05.trusted_keys import OVERLAP, PublicKey, PublicKeys, TrustedKey, counts_at

SECOND = timedelta(seconds=1)
BEGIN = datetime(2026, 1, 1, tzinfo=UTC)
CHANGE = datetime(2026, 12, 20, tzinfo=UTC)
NOW = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
CLASSES = ["busy", "quiet"]


@pytest.fixture
def old() -> Signer:
    return Signer(Ed25519PrivateKey.generate())


@pytest.fixture
def new() -> Signer:
    return Signer(Ed25519PrivateKey.generate())


@pytest.fixture
def keys(old: Signer, new: Signer) -> PublicKeys:
    return {
        old.key_id: TrustedKey(old.public_key, BEGIN, CHANGE),
        new.key_id: TrustedKey(new.public_key, CHANGE),
    }


@pytest.fixture
def register(observer: Conn) -> Conn:
    for name in CLASSES:
        for number in range(1, 5):
            append(observer, name, {"student": f"s{number}", "marks": 40 + number})
    return observer


def anchored(conn: Conn, signer: Signer, keys: PublicKeys, at: datetime) -> AnchorRun:
    return anchor_all(conn, signer, keys, clock=lambda: at)


def found(
    conn: Conn, anchors: list[Anchor], keys: PublicKeys, at: datetime = NOW
) -> dict[str, tuple[int, int, bool] | str]:
    return {
        stream: (result.head.seq, result.anchored, result.relies_on_a_retired_key)
        if isinstance(result, Checked)
        else f"entry {result.seq}: {result.reason}"
        for stream, result in check_all(conn, anchors, keys, clock=lambda: at).items()
    }


def rewrite_everything(conn: Conn, stream: str) -> None:
    rows = conn.execute(
        "SELECT seq, payload FROM register_entries WHERE stream = %s ORDER BY seq", (stream,)
    ).fetchall()
    previous = bytes(32)
    for seq, payload in rows:
        payload["marks"] = 99
        entry_hash = hash_entry(stream, seq, previous, payload)
        conn.execute(
            "UPDATE register_entries SET payload = %s, prev_hash = %s, entry_hash = %s"
            " WHERE stream = %s AND seq = %s",
            (json.dumps(payload), previous, entry_hash, stream, seq),
        )
        previous = entry_hash
    conn.execute("UPDATE register_heads SET head_hash = %s WHERE stream = %s", (previous, stream))


def test_a_log_anchored_under_two_successive_keys_verifies(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    anchored(register, old, keys, CHANGE - SECOND)
    append(register, "busy", {"student": "s5", "marks": 45})
    anchored(register, new, keys, CHANGE)
    signed_by = [anchor.key_id for anchor in anchors_in(register) if anchor.stream == "busy"]
    assert signed_by == [old.key_id, new.key_id]
    assert found(register, anchors_in(register), keys) == {
        "busy": (5, 5, False),
        "quiet": (4, 4, False),
    }


@pytest.mark.parametrize(
    ("at", "is_inside"),
    [
        (BEGIN - SECOND, False),
        (BEGIN, True),
        (CHANGE - SECOND, True),
        (CHANGE, False),
        (NOW, False),
    ],
)
def test_an_anchor_signed_outside_the_period_of_its_key_is_rejected(
    register: Conn, old: Signer, keys: PublicKeys, at: datetime, is_inside: bool
) -> None:
    anchor = old.sign("busy", verify(register, "busy"), at)
    without_periods = {old.key_id: old.public_key}
    assert found(register, [anchor], without_periods)["busy"] == (4, 4, False)
    result = check_all(register, [anchor], keys)["busy"]
    if is_inside:
        assert result == Checked(verify(register, "busy"), 4, relies_on_a_retired_key=True)
    else:
        assert isinstance(result, AnchorRejected)
        assert (result.seq, result.reason) == (
            4,
            "its anchor was signed outside the period of its key",
        )


def test_one_anchor_outside_its_period_is_an_alarm_next_to_a_good_one(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    head = verify(register, "busy")
    anchors = [new.sign("busy", head, NOW), old.sign("busy", head, NOW)]
    assert found(register, anchors, keys)["busy"] == (
        "entry 4: its anchor was signed outside the period of its key"
    )


def test_a_period_does_not_replace_the_signature(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    forged = dataclasses.replace(
        new.sign("busy", verify(register, "busy"), BEGIN), key_id=old.key_id
    )
    assert found(register, [forged], keys)["busy"] == (
        "entry 4: its anchor has a signature that does not fit"
    )


@pytest.mark.parametrize("at", ["yesterday", "", "2026-12-32T10:00:00Z", "2026-06-01T10:00:00"])
def test_a_signed_time_that_is_none_is_in_no_period(
    register: Conn, old: Signer, keys: PublicKeys, at: str
) -> None:
    head = verify(register, "busy")
    statement: JsonValue = {"stream": "busy", "seq": 4, "head": head.entry_hash.hex(), "at": at}
    signature = old.sign_statement(PURPOSE, statement)
    anchor = Anchor("busy", 4, head.entry_hash, at, old.key_id, signature)
    assert found(register, [anchor], {old.key_id: old.public_key})["busy"] == (4, 4, False)
    assert isinstance(check_all(register, [anchor], keys)["busy"], AnchorRejected)


@pytest.mark.parametrize(
    ("first", "last", "counts"),
    [
        (None, None, True),
        (None, NOW, False),
        (None, NOW + SECOND, True),
        (NOW, None, True),
        (NOW + SECOND, None, False),
    ],
)
def test_an_open_end_of_a_period_has_no_limit(
    old: Signer, first: datetime | None, last: datetime | None, counts: bool
) -> None:
    assert counts_at(TrustedKey(old.public_key, first, last), NOW) is counts
    assert counts_at(old.public_key, NOW)


@pytest.mark.parametrize(
    ("first", "last"), [(NOW, NOW), (NOW, BEGIN), (NOW.replace(tzinfo=None), None)]
)
def test_a_period_that_cannot_be_is_refused(
    old: Signer, first: datetime, last: datetime | None
) -> None:
    with pytest.raises(ValueError, match="period of a key"):
        TrustedKey(old.public_key, first, last)


def test_quiet_classes_are_handed_over_to_the_new_key_once(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    anchored(register, old, keys, BEGIN)
    assert found(register, anchors_in(register), keys, CHANGE - SECOND)["quiet"] == (4, 4, False)
    assert found(register, anchors_in(register), keys, CHANGE)["quiet"] == (4, 4, True)
    handed_over = anchored(register, new, keys, NOW)
    assert [(one.stream, one.seq, one.key_id) for one in handed_over.made] == [
        (name, 4, new.key_id) for name in CLASSES
    ]
    assert found(register, anchors_in(register), keys)["quiet"] == (4, 4, False)
    assert anchored(register, new, keys, NOW + SECOND).made == []


@pytest.mark.parametrize("has_been_anchored", [False, True])
def test_the_job_stores_nothing_with_a_key_outside_its_period(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys, has_been_anchored: bool
) -> None:
    if has_been_anchored:
        anchored(register, old, keys, BEGIN)
    before = anchors_in(register)
    for signer, at in ((old, CHANGE), (new, CHANGE - SECOND)):
        append(register, "busy", {"student": "s6", "marks": 46})
        with pytest.raises(ValueError, match="outside the period of its key"):
            anchored(register, signer, keys, at)
    assert anchors_in(register) == before


def test_the_next_key_finishes_a_run_during_which_the_old_one_ended(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    times = iter([CHANGE - SECOND, CHANGE])
    with pytest.raises(ValueError, match="quiet is not anchored"):
        anchor_all(register, old, keys, clock=lambda: next(times))
    assert [anchor.stream for anchor in anchors_in(register)] == ["busy"]
    anchored(register, new, keys, CHANGE)
    assert found(register, anchors_in(register), keys) == {
        "busy": (4, 4, False),
        "quiet": (4, 4, False),
    }


@pytest.mark.demonstration
def test_a_stolen_retired_key_can_be_dated_back_and_only_a_witness_notices(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    anchored(register, old, keys, BEGIN)
    witness = anchored(register, new, keys, NOW).good
    rewrite_everything(register, "busy")
    forged = old.sign("busy", verify(register, "busy"), CHANGE - SECOND)
    assert found(register, [forged], keys)["busy"] == (4, 4, True)
    with_witness = check_all(register, [forged, *witness], keys)["busy"]
    assert isinstance(with_witness, ChainBroken)


def test_receipts_of_a_common_root_follow_the_same_periods(
    register: Conn, old: Signer, new: Signer, keys: PublicKeys
) -> None:
    first = anchor_together(register, old, keys, [], clock=lambda: BEGIN).receipts
    append(register, "busy", {"student": "s5", "marks": 45})
    second = anchor_together(register, new, keys, first.values(), clock=lambda: NOW)
    assert second.refused == {}
    both = [first["busy"], second.receipts["busy"]]
    assert verify_with_receipts(register, "busy", both, keys).anchored == 5
    late = anchor_together(
        register, old, {old.key_id: old.public_key}, [], clock=lambda: NOW
    ).receipts
    with pytest.raises(ReceiptRejected, match="outside the period of its key"):
        verify_with_receipts(register, "busy", [late["busy"]], keys)
    with pytest.raises(ValueError, match="nothing is signed"):
        anchor_together(register, old, keys, [], clock=lambda: NOW)


def as_text(signer: Signer, period: str = "") -> str:
    return signer.public_key.public_bytes_raw().hex() + period


def set_public_keys(monkeypatch: pytest.MonkeyPatch, *keys: str) -> dict[str, PublicKey]:
    monkeypatch.setenv("ANCHOR_PUBLIC_KEYS", ",".join(keys))
    return public_keys_from_environment()


def test_periods_come_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, old: Signer, new: Signer
) -> None:
    begin, change = "2026-01-01T00:00:00Z", "2026-12-20T00:00:00Z"
    for written, expected in {
        "": old.public_key,
        "@/": TrustedKey(old.public_key),
        f"@{begin}/": TrustedKey(old.public_key, BEGIN),
        f"@/{change}": TrustedKey(old.public_key, None, CHANGE),
        f"@{begin}/{change}": TrustedKey(old.public_key, BEGIN, CHANGE),
    }.items():
        both = set_public_keys(monkeypatch, as_text(old, written), as_text(new))
        assert both == {old.key_id: expected, new.key_id: new.public_key}


@pytest.mark.parametrize(
    "period",
    [
        "@",
        "@2026-01-01T00:00:00Z",
        "@2026-01-01/",
        "@2026-01-01T00:00:00+00:00/",
        "@2026-02-30T00:00:00Z/",
        "@2026-12-20T00:00:00Z/2026-01-01T00:00:00Z",
        "@2026-01-01T00:00:00Z/2026-01-01T00:00:00Z",
        "@ /",
        "@//",
        "@/@/",
    ],
)
def test_a_malformed_period_is_refused(
    monkeypatch: pytest.MonkeyPatch, old: Signer, period: str
) -> None:
    with pytest.raises(ValueError, match="ANCHOR_PUBLIC_KEYS") as caught:
        set_public_keys(monkeypatch, as_text(old, period))
    assert as_text(old)[:12] not in str(caught.value)


def test_a_key_with_two_different_periods_is_refused(
    monkeypatch: pytest.MonkeyPatch, old: Signer
) -> None:
    ended = as_text(old, "@/2026-12-20T00:00:00Z")
    assert len(set_public_keys(monkeypatch, ended, ended)) == 1
    for other in (as_text(old), as_text(old, "@/2026-12-21T00:00:00Z")):
        with pytest.raises(ValueError, match="two different periods"):
            set_public_keys(monkeypatch, ended, other)


def test_rotate_key_keeps_the_old_keys_and_gives_them_an_end(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], old: Signer, new: Signer
) -> None:
    at = NOW + timedelta(milliseconds=700)
    monkeypatch.setattr(school, "utc_now", lambda: at)
    later = Signer(Ed25519PrivateKey.generate())
    set_public_keys(
        monkeypatch,
        as_text(new, "@/2026-12-20T00:00:00Z"),
        as_text(old),
        as_text(later, "@2026-12-30T00:00:00Z/"),
    )
    assert school.rotate_key() == 0
    for line in capsys.readouterr().out.splitlines():
        name, _, value = line.removeprefix("export ").partition("=")
        monkeypatch.setenv(name, value)
    signer, keys = signer_from_environment(), public_keys_from_environment()
    assert keys == {
        new.key_id: TrustedKey(new.public_key, None, CHANGE),
        old.key_id: TrustedKey(old.public_key, None, NOW + OVERLAP),
        later.key_id: TrustedKey(later.public_key, datetime(2026, 12, 30, tzinfo=UTC)),
        signer.key_id: TrustedKey(signer.public_key, NOW),
    }
    assert counts_at(keys[old.key_id], at)
    assert counts_at(keys[signer.key_id], at)
