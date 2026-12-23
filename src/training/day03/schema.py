"""A3.2 to A3.5 · The tables behind the order endpoints and the reconciler."""

from training.day02.transactions import Conn

ORDERS = """
CREATE TABLE orders (
    order_id     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id    text    NOT NULL,
    book_id      text    NOT NULL,
    quantity     integer NOT NULL CHECK (quantity > 0),
    placed_at    timestamptz NOT NULL DEFAULT now(),
    status       text    NOT NULL DEFAULT 'placed' CHECK (
        status IN ('placed', 'payment_pending', 'paid', 'payment_failed', 'payment_unknown')
    ),
    amount_minor bigint CHECK (amount_minor > 0),
    payment_key  text UNIQUE,
    charge_id    text,
    address      text,
    version      integer NOT NULL DEFAULT 1,
    CONSTRAINT paid_means_charged CHECK ((status = 'paid') = (charge_id IS NOT NULL)),
    CONSTRAINT payment_has_key_and_amount CHECK (
        status = 'placed' OR (payment_key IS NOT NULL AND amount_minor IS NOT NULL)
    )
)
"""

IDEMPOTENCY_KEYS = """
CREATE TABLE idempotency_keys (
    client_id     text  NOT NULL,
    key           text  NOT NULL,
    request_hash  bytea NOT NULL,
    response_code integer,
    response_body jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, key)
)
"""

PAYMENT_RECONCILIATIONS = """
CREATE TABLE payment_reconciliations (
    order_id      bigint PRIMARY KEY REFERENCES orders,
    reason        text        NOT NULL,
    opened_at     timestamptz NOT NULL DEFAULT now(),
    claim_id      uuid,
    claimed_until timestamptz,
    checked_at    timestamptz,
    evidence      text,
    settled_at    timestamptz,
    CONSTRAINT claims_have_an_end CHECK ((claim_id IS NULL) = (claimed_until IS NULL)),
    CONSTRAINT settled_on_evidence CHECK (settled_at IS NULL OR evidence IS NOT NULL)
)
"""


def create_tables(conn: Conn) -> None:
    for statement in (ORDERS, IDEMPOTENCY_KEYS, PAYMENT_RECONCILIATIONS):
        conn.execute(statement)
