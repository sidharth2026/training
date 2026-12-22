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

USHERS = """
CREATE TABLE ushers (
    usher   text    PRIMARY KEY,
    show_id bigint  NOT NULL REFERENCES shows,
    on_duty boolean NOT NULL
)
"""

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

JOBS = """
CREATE TABLE jobs (
    job_id  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    payload text NOT NULL,
    done_at timestamptz
)
"""


def create_tables(conn: Conn) -> None:
    for statement in (SHOWS, TICKETS, USHERS, BTREE_GIST, BOOKINGS, JOBS):
        conn.execute(statement)
