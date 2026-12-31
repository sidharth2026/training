"""A6.3 to A6.5 · One person asks, another agrees to exactly that, and money moves once."""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

import httpx
import psycopg
from pydantic import ValidationError

from training.day02.transactions import Conn, run_with_retry
from training.day03.errors import without_data
from training.day03.payments import (
    Charge,
    NotPaid,
    Outcome,
    Paid,
    Payments,
    Reply,
    Unknown,
    describe,
    look_up_charge,
)
from training.day05.canonical import JsonValue, canonical_json
from training.day06.identity import Proof, use_code

log = logging.getLogger(__name__)

type ClaimState = Literal["submitted", "approved", "paying", "paid", "rejected"]
type Result = Literal["paid", "not_paid"]

NO_SUCH_CHARGE: Final = {"detail": "no charge with that key"}

ADD_CLAIM: Final = """
INSERT INTO claims (claim_id, claimant, request_key, amount_minor, currency, state)
VALUES (%s, %s, %s, %s, %s, 'submitted')
ON CONFLICT (claimant, request_key) DO NOTHING
"""

FIND_SUBMISSION: Final = """
SELECT claim_id, claimant, amount_minor, currency, state
  FROM claims WHERE claimant = %s AND request_key = %s
"""

FIND_CLAIM: Final = """
SELECT claim_id, claimant, amount_minor, currency, state FROM claims WHERE claim_id = %s
"""

LOCK_CLAIM: Final = f"{FIND_CLAIM} FOR UPDATE"

LOCK_APPROVAL: Final = "SELECT approval_id FROM approvals WHERE approval_id = %s FOR UPDATE"

HAS_LIVE_APPROVAL: Final = """
SELECT EXISTS (
    SELECT FROM approvals
     WHERE claim_id = %s AND spent_at IS NULL AND clock_timestamp() < expires_at
)
"""

ADD_APPROVAL: Final = """
INSERT INTO approvals (approval_id, claim_id, request_hash, approver, expires_at)
VALUES (%s, %s, %s, %s, to_timestamp(ceil(extract(epoch FROM clock_timestamp() + %s))))
RETURNING expires_at
"""

MOVE_CLAIM: Final = "UPDATE claims SET state = %s WHERE claim_id = %s"

SPEND: Final = """
WITH clock AS MATERIALIZED (SELECT clock_timestamp() AS now)
UPDATE approvals
   SET spent_at = clock.now, spent_by = %s
  FROM clock
 WHERE approval_id = %s AND claim_id = %s AND request_hash = %s
   AND spent_at IS NULL AND clock.now < expires_at
RETURNING approval_id
"""

START_PAYING: Final = """
UPDATE claims SET state = 'paying'
 WHERE claim_id = %s AND state = 'approved'
   AND claimant = %s AND amount_minor = %s AND currency = %s
RETURNING claim_id
"""

LOCK_OUTCOME: Final = """
SELECT outcome, charge_id FROM approvals WHERE approval_id = %s AND claim_id = %s FOR UPDATE
"""

FIND_FAILED: Final = """
SELECT approval_id FROM approvals
 WHERE claim_id = %s AND approval_id <> %s AND outcome = 'not_paid'
 ORDER BY spent_at, approval_id
"""

RECORD_OUTCOME: Final = """
UPDATE approvals
   SET outcome = %s, charge_id = %s, settled_at = clock_timestamp()
 WHERE approval_id = %s AND claim_id = %s AND spent_at IS NOT NULL AND outcome IS NULL
RETURNING approval_id
"""

FINISH_PAYING: Final = """
UPDATE claims SET state = %s WHERE claim_id = %s AND state = 'paying' RETURNING claim_id
"""

REJECT: Final = """
UPDATE claims SET state = 'rejected'
 WHERE claim_id = %s AND state IN ('submitted', 'approved')
RETURNING claim_id
"""


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class PayoutRequest:
    claim_id: str
    payee: str
    amount_minor: int
    currency: str

    @property
    def as_bytes(self) -> bytes:
        request: dict[str, JsonValue] = {
            "action": "payout",
            "claim_id": self.claim_id,
            "payee": self.payee,
            "amount_minor": self.amount_minor,
            "currency": self.currency,
        }
        return canonical_json(request)

    @property
    def hash(self) -> bytes:
        return hashlib.sha256(b"payout\x00" + self.as_bytes).digest()


@dataclass(frozen=True, slots=True)
class Claim:
    claim_id: str
    claimant: str
    amount_minor: int
    currency: str
    state: ClaimState

    @property
    def request(self) -> PayoutRequest:
        return PayoutRequest(self.claim_id, self.claimant, self.amount_minor, self.currency)


@dataclass(frozen=True, slots=True)
class Approval:
    approval_id: str
    request_hash: bytes
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class Payout:
    approval_id: str
    outcome: Result | None
    state: ClaimState
    charge_id: str | None = None
    is_news: bool = False


def submit(conn: Conn, claimant: str, request_key: str, amount_minor: int, currency: str) -> Claim:
    def work(conn: Conn) -> Claim:
        claim_id = f"clm-{secrets.token_hex(16)}"
        conn.execute(ADD_CLAIM, (claim_id, claimant, request_key, amount_minor, currency))
        row = conn.execute(FIND_SUBMISSION, (claimant, request_key)).fetchone()
        assert row is not None
        claim = Claim(*row)
        if (claim.amount_minor, claim.currency) != (amount_minor, currency):
            raise Refused("IDEMPOTENCY_KEY_REUSED")
        return claim

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def find_claim(conn: Conn, claim_id: str) -> Claim:
    claim = _claim(conn, FIND_CLAIM, claim_id)
    if claim is None:
        raise Refused("CLAIM_NOT_FOUND")
    return claim


def approve(
    conn: Conn,
    claim_id: str,
    approver: str,
    limit_minor: int,
    hash_shown: str,
    ttl: timedelta,
    proof: Proof | None = None,
) -> Approval:
    def work(conn: Conn) -> Approval:
        claim = _claim(conn, LOCK_CLAIM, claim_id)
        if claim is None:
            raise Refused("CLAIM_NOT_FOUND")
        if approver == claim.claimant:
            raise Refused("APPROVER_IS_CLAIMANT")
        if claim.amount_minor > limit_minor:
            raise Refused("ABOVE_LIMIT")
        if not _awaits_approval(conn, claim):
            raise Refused("CLAIM_NOT_AWAITING_APPROVAL")
        request_hash = claim.request.hash
        if request_hash.hex() != hash_shown:
            raise Refused("CLAIM_CHANGED")
        if proof is not None:
            use_code(conn, proof)
        approval_id = f"apr-{secrets.token_hex(16)}"
        added = conn.execute(
            ADD_APPROVAL, (approval_id, claim_id, request_hash, approver, ttl)
        ).fetchone()
        assert added is not None
        conn.execute(MOVE_CLAIM, ("approved", claim_id))
        return Approval(approval_id, request_hash, added[0])

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def begin_payout(conn: Conn, approval_id: str, request: PayoutRequest, executor: str) -> None:
    def work(conn: Conn) -> None:
        if not _can_be_stored(approval_id) or _claim(conn, LOCK_CLAIM, request.claim_id) is None:
            raise Refused("APPROVAL_SPENT_EXPIRED_OR_UNKNOWN")
        conn.execute(LOCK_APPROVAL, (approval_id,))
        spent = conn.execute(SPEND, (executor, approval_id, request.claim_id, request.hash))
        if spent.fetchone() is None:
            raise Refused("APPROVAL_SPENT_EXPIRED_OR_UNKNOWN")
        moved = conn.execute(
            START_PAYING,
            (request.claim_id, request.payee, request.amount_minor, request.currency),
        )
        if moved.fetchone() is None:
            raise Refused("CLAIM_CHANGED_SINCE_APPROVAL")

    run_with_retry(conn, work, isolation="READ COMMITTED")


def record_outcome(conn: Conn, claim_id: str, approval_id: str, outcome: Outcome) -> Payout:
    def work(conn: Conn) -> Payout:
        claim = _claim(conn, LOCK_CLAIM, claim_id)
        on_record = conn.execute(LOCK_OUTCOME, (approval_id, claim_id)).fetchone()
        if claim is None or on_record is None:
            raise LookupError("the approval is gone")
        result, charge_id = on_record
        if result is not None:
            if isinstance(outcome, Paid) and outcome.charge_id != charge_id:
                raise LookupError("another outcome is on record")
            return Payout(approval_id, result, claim.state, charge_id)
        match outcome:
            case Unknown():
                return Payout(approval_id, None, claim.state)
            case Paid(charge_id):
                payout = Payout(approval_id, "paid", "paid", charge_id, is_news=True)
            case NotPaid():
                payout = Payout(approval_id, "not_paid", "submitted", is_news=True)
        recorded = conn.execute(
            RECORD_OUTCOME, (payout.outcome, payout.charge_id, approval_id, claim_id)
        )
        finished = conn.execute(FINISH_PAYING, (payout.state, claim_id))
        if recorded.fetchone() is None or finished.fetchone() is None:
            raise LookupError("the claim is no longer being paid with this approval")
        return payout

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def reject(conn: Conn, claim_id: str) -> bool:
    def work(conn: Conn) -> bool:
        return conn.execute(REJECT, (claim_id,)).fetchone() is not None

    return run_with_retry(conn, work, isolation="READ COMMITTED")


def find_failed(conn: Conn, claim_id: str, approval_id: str) -> list[str]:
    return [found for (found,) in conn.execute(FIND_FAILED, (claim_id, approval_id))]


def has_late_charges(paystub: httpx.Client, approval_id: str, failed: list[str]) -> bool:
    replies = {earlier: look_up_charge(paystub, earlier) for earlier in failed}
    charges = {earlier: charge_in(reply) for earlier, reply in replies.items()}
    unclear = [
        earlier
        for earlier, reply in replies.items()
        if charges[earlier] is None and not has_no_such_charge(reply)
    ]
    for earlier, charge in charges.items():
        if charge is not None:
            log.error(
                "approval %s is not paid: PayStub has charge %s for approval %s,"
                " which is on record as not paid; a person has to look",
                approval_id,
                charge.charge_id,
                earlier,
            )
    has_charges = any(charge is not None for charge in charges.values())
    for earlier in [] if has_charges else unclear:
        log.warning(
            "approval %s is not paid yet: asked about approval %s, PayStub answered %s",
            approval_id,
            earlier,
            describe(replies[earlier]),
        )
    return has_charges or bool(unclear)


def has_no_such_charge(reply: Reply) -> bool:
    if isinstance(reply, httpx.RequestError) or reply.status_code != 404:
        return False
    try:
        return bool(reply.json() == NO_SUCH_CHARGE)
    except ValueError:
        return False


def charge_in(reply: Reply) -> Charge | None:
    if isinstance(reply, httpx.RequestError) or reply.status_code != 200:
        return None
    try:
        return Charge.model_validate_json(reply.content)
    except ValidationError:
        return None


@dataclass(frozen=True, slots=True)
class PayDesk:
    dsn: str
    paystub: httpx.Client
    payments: Payments

    def connect(self) -> Conn:
        return psycopg.connect(self.dsn, autocommit=True)

    def pay(self, approval_id: str, request: PayoutRequest, executor: str) -> Payout:
        with self.connect() as conn:
            begin_payout(conn, approval_id, request, executor)
        charge_id = None
        try:
            with self.connect() as conn:
                failed = find_failed(conn, request.claim_id, approval_id)
            outcome: Outcome = Unknown("an earlier payment of this claim is in doubt")
            if not has_late_charges(self.paystub, approval_id, failed):
                outcome = self.payments.pay(approval_id, request.amount_minor)
            charge_id = outcome.charge_id if isinstance(outcome, Paid) else None
            with self.connect() as conn:
                payout = record_outcome(conn, request.claim_id, approval_id, outcome)
        except Exception as error:
            log.error(
                "the payment of approval %s is not recorded, its charge is %s: %s",
                approval_id,
                charge_id,
                without_data(error),
            )
            raise
        if payout.outcome is None and isinstance(outcome, Unknown):
            log.warning(
                "the payment of approval %s has no known outcome: %s", approval_id, outcome.reason
            )
        return payout


def _claim(conn: Conn, query: str, claim_id: str) -> Claim | None:
    if not _can_be_stored(claim_id):
        return None
    row = conn.execute(query.encode(), (claim_id,)).fetchone()
    return None if row is None else Claim(*row)


def _awaits_approval(conn: Conn, claim: Claim) -> bool:
    if claim.state != "approved":
        return claim.state == "submitted"
    row = conn.execute(HAS_LIVE_APPROVAL, (claim.claim_id,)).fetchone()
    return row == (False,)


def _can_be_stored(text: str) -> bool:
    try:
        return b"\0" not in text.encode("utf-8")
    except UnicodeEncodeError:
        return False
