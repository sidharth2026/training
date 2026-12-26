"""A4.2 · Start the ticket shop by hand: uv run python -m training.day04.tickets [--reset]"""

import argparse
import os

import psycopg
import uvicorn
from psycopg.conninfo import make_conninfo

from training.day03.config import paystub_client
from training.day04.api import create_app
from training.day04.schema import create_tables

CLIENTS = {"test-token": "demo"}
TICKET_PRICE_MINOR = 250_000
CAPACITY = 10


def concerts_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=concerts")


def prepare_database(dsn: str, *, reset: bool) -> int:
    with psycopg.connect(dsn) as conn:
        if reset:
            conn.execute("DROP SCHEMA IF EXISTS concerts CASCADE")
        conn.execute("CREATE SCHEMA IF NOT EXISTS concerts")
        found = conn.execute(
            "SELECT to_regclass('concerts.holds'), to_regclass('concerts.payments')"
        ).fetchone()
        if found == (None, None):
            create_tables(conn)
        elif found is None or None in found:
            raise SystemExit("the ticket shop's tables are from an older version: use --reset")
        event = conn.execute("SELECT event_id FROM events ORDER BY event_id LIMIT 1").fetchone()
        if event is None:
            event = conn.execute(
                "INSERT INTO events (name, capacity) VALUES ('concert', %s) RETURNING event_id",
                (CAPACITY,),
            ).fetchone()
        assert event is not None
        return int(event[0])


app = create_app(concerts_dsn(), CLIENTS, TICKET_PRICE_MINOR, paystub_client())


def main() -> None:
    parser = argparse.ArgumentParser(description="The concert's ticket shop on port 8000.")
    parser.add_argument("--reset", action="store_true", help="delete all events and holds first")
    reset: bool = parser.parse_args().reset
    event_id = prepare_database(concerts_dsn(), reset=reset)
    print(f"Selling tickets at http://127.0.0.1:8000/events/{event_id}/purchases", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
