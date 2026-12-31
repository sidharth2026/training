"""A6.3 to A6.6 · Submit a claim, look at it, approve it, pay it."""

import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from math import ceil
from typing import Annotated, Any, Final, Literal

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from training.day03.api import ClientId, IdempotencyKey, bookshop_api
from training.day03.payments import Payments
from training.day05.anchors import in_utc, utc_now
from training.day05.canonical import MAX_INTEGER, NotCanonicalisable, canonical_json
from training.day05.trusted_keys import PublicKeys, counts_at
from training.day06.approvals import (
    Claim,
    PayDesk,
    PayoutRequest,
    Refused,
    Result,
    approve,
    find_claim,
    submit,
)
from training.day06.identity import Approvers, NotProven
from training.day06.tokens import TokenInvalid, TokenSigner, verify

ISSUER: Final = "approvals"
AUDIENCE: Final = "payouts"
LONGEST_NAME: Final = 200
SHORTEST_TTL: Final = timedelta(seconds=1)
LONGEST_TTL: Final = timedelta(days=1)

REFUSALS: Final[Mapping[str, tuple[int, str]]] = {
    "IDEMPOTENCY_KEY_REUSED": (422, "same key, different claim"),
    "CLAIM_NOT_FOUND": (404, "no such claim"),
    "APPROVER_IS_CLAIMANT": (403, "somebody else has to approve this claim"),
    "APPROVER_NOT_PROVEN": (403, "the password or the code is not right"),
    "ABOVE_LIMIT": (403, "the amount is above what you may approve"),
    "CLAIM_NOT_AWAITING_APPROVAL": (409, "this claim is not waiting for an approval"),
    "CLAIM_CHANGED": (409, "the claim is not what you were shown; look at it again"),
    "SIGNING_KEY_RETIRED": (503, "nothing can be approved until the service has its new key"),
    "TOKEN_INVALID": (403, "the approval is not valid"),
    "REQUEST_DOES_NOT_MATCH_APPROVAL": (403, "this is not the payment that was approved"),
    "APPROVAL_SPENT_EXPIRED_OR_UNKNOWN": (409, "the approval cannot be used any more"),
    "CLAIM_CHANGED_SINCE_APPROVAL": (409, "the claim has changed since it was approved"),
}

STATUS_CODES: Final[Mapping[Result | None, int]] = {"paid": 200, "not_paid": 402, None: 202}


class Body(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)


class NewClaim(Body):
    amount_minor: Annotated[int, Field(ge=1, le=MAX_INTEGER)]
    currency: Literal["INR"]


class NewApproval(Body):
    request_hash: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    password: SecretStr = SecretStr("")
    code: SecretStr = SecretStr("")


class NewPayment(Body):
    payee: str
    amount_minor: int
    currency: str
    approval: str


def create_app(
    dsn: str,
    clients: Mapping[str, str],
    limits: Mapping[str, int],
    signer: TokenSigner,
    keys: PublicKeys,
    paystub: httpx.Client,
    *,
    approvers: Approvers | None = None,
    ttl: timedelta = timedelta(minutes=10),
    now: Callable[[], datetime] = utc_now,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FastAPI:
    _check_settings(clients, limits, signer, keys, ttl)
    desk = PayDesk(dsn, paystub, Payments(paystub, clock=clock, sleep=sleep))
    app = bookshop_api(clients)
    app.title = "Expense claims"

    @app.exception_handler(Refused)
    async def refuse(_: object, refused: Refused) -> JSONResponse:
        status_code, detail = REFUSALS[refused.code]
        return JSONResponse({"code": refused.code, "detail": detail}, status_code)

    @app.post("/claims", status_code=201)
    def post_claims(claimant: ClientId, key: IdempotencyKey, claim: NewClaim) -> dict[str, Any]:
        with desk.connect() as conn:
            return _shown(submit(conn, claimant, key, claim.amount_minor, claim.currency))

    @app.get("/claims/{claim_id}")
    def get_claim(claim_id: str, _: ClientId) -> dict[str, Any]:
        with desk.connect() as conn:
            return _shown(find_claim(conn, claim_id))

    @app.post("/claims/{claim_id}/approval", status_code=201)
    def post_approval(claim_id: str, approver: ClientId, seen: NewApproval) -> dict[str, Any]:
        if signer.kid not in keys or not counts_at(keys[signer.kid], now()):
            raise Refused("SIGNING_KEY_RETIRED")
        limit_minor = limits.get(approver, 0)
        with desk.connect() as conn:
            try:
                proof = None
                if approvers is not None:
                    proof = approvers.prove(conn, approver, seen.password, seen.code, now())
                given = approve(
                    conn, claim_id, approver, limit_minor, seen.request_hash, ttl, proof
                )
            except NotProven:
                raise Refused("APPROVER_NOT_PROVEN") from None
        token = signer.sign(
            {
                "iss": ISSUER,
                "aud": AUDIENCE,
                "sub": claim_id,
                "jti": given.approval_id,
                "req": given.request_hash.hex(),
                "apr": approver,
                "exp": int(given.expires_at.timestamp()),
            }
        )
        return {
            "approval_id": given.approval_id,
            "expires_at": in_utc(given.expires_at),
            "token": token,
        }

    @app.post("/claims/{claim_id}/payment")
    def post_payment(claim_id: str, executor: ClientId, wanted: NewPayment) -> JSONResponse:
        try:
            proof = verify(
                wanted.approval,
                keys,
                issuer=ISSUER,
                audience=AUDIENCE,
                now=now(),
                life=ttl,
            )
        except TokenInvalid:
            raise Refused("TOKEN_INVALID") from None
        request = PayoutRequest(claim_id, wanted.payee, wanted.amount_minor, wanted.currency)
        if not _is_for(proof.get("req"), request):
            raise Refused("REQUEST_DOES_NOT_MATCH_APPROVAL")
        payout = desk.pay(str(proof["jti"]), request, executor)
        body = {
            "claim_id": claim_id,
            "approval_id": payout.approval_id,
            "state": payout.state,
            "charge_id": payout.charge_id,
        }
        return JSONResponse(body, STATUS_CODES[payout.outcome])

    return app


def _shown(claim: Claim) -> dict[str, Any]:
    return {
        "claim_id": claim.claim_id,
        "claimant": claim.claimant,
        "amount_minor": claim.amount_minor,
        "currency": claim.currency,
        "state": claim.state,
        "request": claim.request.as_bytes.decode("utf-8"),
        "request_hash": claim.request.hash.hex(),
    }


def _is_for(approved_hash: object, request: PayoutRequest) -> bool:
    try:
        return approved_hash == request.hash.hex()
    except NotCanonicalisable:
        return False


def _check_settings(
    clients: Mapping[str, str],
    limits: Mapping[str, int],
    signer: TokenSigner,
    keys: PublicKeys,
    ttl: timedelta,
) -> None:
    if not SHORTEST_TTL <= ttl <= LONGEST_TTL:
        raise ValueError("an approval lasts between one second and one day")
    if any(limit < 0 for limit in limits.values()):
        raise ValueError("a limit must not be negative")
    for name in {*clients.values(), *limits}:
        if not 1 <= len(name) <= LONGEST_NAME or "\0" in name:
            raise ValueError(f"a name has 1 to {LONGEST_NAME} characters and no NUL")
        try:
            canonical_json(name)
        except NotCanonicalisable as error:
            raise ValueError(f"a name has no canonical form: {error}") from None
    at = utc_now()
    expires = ceil((at + ttl).timestamp())
    probe = signer.sign({"iss": ISSUER, "aud": AUDIENCE, "jti": "probe", "exp": expires})
    try:
        verify(
            probe,
            keys,
            issuer=ISSUER,
            audience=AUDIENCE,
            now=at,
            life=ttl,
        )
    except TokenInvalid:
        raise ValueError("the keys do not verify what the signer signs") from None
