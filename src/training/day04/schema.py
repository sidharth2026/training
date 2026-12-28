"""A4.1, A4.2 and A4.7 · The tables behind the ticket sale."""

from training.day02.transactions import Conn

EVENTS = """
CREATE TABLE events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name     text    NOT NULL,
    capacity integer NOT NULL CHECK (capacity >= 0)
)
"""

HOLDS = r"""
CREATE TABLE holds (
    hold_id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id           bigint  NOT NULL REFERENCES events,
    request_id         text    NOT NULL UNIQUE,
    quantity           integer NOT NULL CHECK (quantity > 0),
    state              text    NOT NULL CHECK (
        state IN ('held', 'confirmed', 'released', 'in_doubt')
    ),
    expires_at         timestamptz NOT NULL,
    payment_started_at timestamptz,
    created_at         timestamptz NOT NULL DEFAULT now(),
    resolved_at        timestamptz,
    evidence           text,
    renewals           integer NOT NULL DEFAULT 0,
    CONSTRAINT renewed_at_most_three_times CHECK (renewals BETWEEN 0 AND 3),
    CONSTRAINT released_on_evidence CHECK (
        state <> 'released' OR payment_started_at IS NULL OR coalesce(evidence ~ '\S', false)
    )
)
"""

HOLDS_DUE = "CREATE INDEX holds_due ON holds (expires_at) WHERE state = 'held'"

RECONCILIATIONS = """
CREATE TABLE reconciliations (
    hold_id     bigint PRIMARY KEY REFERENCES holds,
    request_id  text NOT NULL,
    reason      text NOT NULL,
    opened_at   timestamptz NOT NULL DEFAULT now(),
    resolved_at timestamptz,
    resolution  text,
    evidence    text
)
"""

PAYMENTS = """
CREATE TABLE payments (
    hold_id      bigint PRIMARY KEY REFERENCES holds,
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    charge_id    text
)
"""


def create_tables(conn: Conn) -> None:
    for statement in (EVENTS, HOLDS, HOLDS_DUE, RECONCILIATIONS, PAYMENTS):
        conn.execute(statement)
