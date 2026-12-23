"""A3.2 · The tables behind POST /orders."""

from training.day02.transactions import Conn

ORDERS = """
CREATE TABLE orders (
    order_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id text    NOT NULL,
    book_id   text    NOT NULL,
    quantity  integer NOT NULL CHECK (quantity > 0),
    placed_at timestamptz NOT NULL DEFAULT now()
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


def create_tables(conn: Conn) -> None:
    for statement in (ORDERS, IDEMPOTENCY_KEYS):
        conn.execute(statement)
