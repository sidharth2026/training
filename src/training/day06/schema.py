"""A6.3 and A6.5 · The tables behind claims, approvals and approvers."""

from training.day02.transactions import Conn

CLAIMS = """
CREATE TABLE claims (
    claim_id     text   PRIMARY KEY,
    claimant     text   NOT NULL,
    request_key  text   NOT NULL,
    amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 9007199254740991),
    currency     text   NOT NULL CHECK (currency = 'INR'),
    state        text   NOT NULL
                 CHECK (state IN ('submitted', 'approved', 'paying', 'paid', 'rejected')),
    submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (claimant, request_key)
)
"""

APPROVALS = """
CREATE TABLE approvals (
    approval_id  text  PRIMARY KEY,
    claim_id     text  NOT NULL REFERENCES claims,
    request_hash bytea NOT NULL CHECK (octet_length(request_hash) = 32),
    approver     text  NOT NULL,
    approved_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at   timestamptz NOT NULL,
    spent_at     timestamptz,
    spent_by     text,
    outcome      text  CHECK (outcome IN ('paid', 'not_paid')),
    charge_id    text,
    settled_at   timestamptz,
    CHECK ((spent_at IS NULL) = (spent_by IS NULL)),
    CHECK (spent_at < expires_at),
    CHECK (outcome IS NULL OR spent_at IS NOT NULL),
    CHECK ((outcome IS NULL) = (settled_at IS NULL)),
    CHECK ((charge_id IS NOT NULL) = (outcome IS NOT DISTINCT FROM 'paid'))
)
"""

ONE_PAYMENT_FOR_EACH_CLAIM = """
CREATE UNIQUE INDEX one_payment_for_each_claim ON approvals (claim_id)
    WHERE spent_at IS NOT NULL AND outcome IS DISTINCT FROM 'not_paid'
"""

APPROVERS = """
CREATE TABLE IF NOT EXISTS approvers (
    name           text   PRIMARY KEY,
    password_hash  text   NOT NULL,
    totp_secret    bytea  NOT NULL,
    last_interval  bigint NOT NULL DEFAULT 0,
    attempts       int    NOT NULL DEFAULT 0,
    counting_since timestamptz NOT NULL DEFAULT '-infinity'
)
"""


def create_tables(conn: Conn) -> None:
    for statement in (CLAIMS, APPROVALS, ONE_PAYMENT_FOR_EACH_CLAIM, APPROVERS):
        conn.execute(statement)
