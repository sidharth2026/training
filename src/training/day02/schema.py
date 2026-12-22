"""The day 2 tables, as created in lab 2."""

from training.day02.transactions import Conn

SHOWS = """
CREATE TABLE shows (
    show_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    title    text    NOT NULL,
    capacity integer NOT NULL CHECK (capacity > 0),
    sold     integer NOT NULL DEFAULT 0,
    CONSTRAINT sold_within_capacity CHECK (sold BETWEEN 0 AND capacity)
)
"""

TICKETS = """
CREATE TABLE tickets (
    ticket_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    show_id   bigint  NOT NULL REFERENCES shows,
    seat_no   integer NOT NULL,
    buyer     text    NOT NULL,
    bought_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (show_id, seat_no)
)
"""

# The lab's table, plus REFERENCES shows: the A2.3 fix locks the show row, so it must exist.
USHERS = """
CREATE TABLE ushers (
    usher   text    PRIMARY KEY,
    show_id bigint  NOT NULL REFERENCES shows,
    on_duty boolean NOT NULL
)
"""


# Reading 2.9. btree_gist gives GiST an `=` for text, so one constraint can say "same room AND
# overlapping time". It goes in public, not the caller's schema, so that dropping a test schema
# does not drop the extension with it.
BTREE_GIST = "CREATE EXTENSION IF NOT EXISTS btree_gist WITH SCHEMA public"

BOOKINGS = """
CREATE TABLE bookings (
    booking_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    room       text      NOT NULL,
    during     tstzrange NOT NULL,
    booked_by  text      NOT NULL,
    CONSTRAINT no_double_booking EXCLUDE USING gist (room WITH =, during WITH &&)
)
"""


# Lab 2, part 7. A job is pending while done_at is null. Being claimed is not stored: the claim is
# the row lock of the transaction that claimed it, so it ends, and cannot be forgotten, when that
# transaction does.
JOBS = """
CREATE TABLE jobs (
    job_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    payload text NOT NULL,
    done_at timestamptz
)
"""


def create_tables(conn: Conn) -> None:
    """Create the day 2 tables in the first schema on the connection's search_path."""
    for statement in (SHOWS, TICKETS, USHERS, BTREE_GIST, BOOKINGS, JOBS):
        conn.execute(statement)
