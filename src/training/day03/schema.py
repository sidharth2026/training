"""A3.2 to A3.7 · The tables behind the bookshop."""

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

KEYS_BY_AGE = "CREATE INDEX keys_by_age ON idempotency_keys (created_at)"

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

OUTBOX = """
CREATE TABLE outbox (
    position     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id     uuid        NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    type         text        NOT NULL,
    payload      jsonb       NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz
)
"""

ONE_EVENT_PER_ORDER = """
CREATE UNIQUE INDEX one_event_per_order ON outbox ((payload ->> 'order_id'))
    WHERE type = 'order_placed'
"""

UNSENT_EVENTS = "CREATE INDEX unsent_events ON outbox (position) WHERE published_at IS NULL"

BROKER_MESSAGES = """
CREATE TABLE broker_messages (
    message_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id        uuid        NOT NULL,
    type            text        NOT NULL,
    payload         jsonb       NOT NULL,
    published_at    timestamptz NOT NULL DEFAULT now(),
    acknowledged_at timestamptz
)
"""

INBOX = """
CREATE TABLE inbox (
    event_id     uuid PRIMARY KEY,
    processed_at timestamptz NOT NULL DEFAULT now()
)
"""

STOCK = """
CREATE TABLE stock (
    book_id  text PRIMARY KEY,
    on_hand  integer NOT NULL CHECK (on_hand >= 0),
    reserved integer NOT NULL DEFAULT 0 CHECK (reserved BETWEEN 0 AND on_hand)
)
"""

STOCK_RESERVATIONS = """
CREATE TABLE stock_reservations (
    order_id bigint PRIMARY KEY,
    book_id  text    NOT NULL,
    quantity integer NOT NULL CHECK (quantity > 0),
    status   text    NOT NULL CHECK (status IN ('reserved', 'short'))
)
"""


def create_tables(conn: Conn) -> None:
    for statement in (
        ORDERS,
        IDEMPOTENCY_KEYS,
        KEYS_BY_AGE,
        PAYMENT_RECONCILIATIONS,
        OUTBOX,
        ONE_EVENT_PER_ORDER,
        UNSENT_EVENTS,
        BROKER_MESSAGES,
        INBOX,
        STOCK,
        STOCK_RESERVATIONS,
    ):
        conn.execute(statement)
