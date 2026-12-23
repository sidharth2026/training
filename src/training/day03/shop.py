"""A3.3 · Start the bookshop by hand: uv run python -m training.day03.shop [--reset]"""

import argparse

import psycopg
import uvicorn

from training.day03.checkout import create_app
from training.day03.config import bookshop_dsn, paystub_client
from training.day03.schema import create_tables

CLIENTS = {"test-token": "demo"}
PRICES = {"sicp-2e": 149_900, "taocp-1": 499_900}


def prepare_database(dsn: str, *, reset: bool) -> None:
    with psycopg.connect(dsn) as conn:
        if reset:
            conn.execute("DROP SCHEMA IF EXISTS bookshop CASCADE")
        conn.execute("CREATE SCHEMA IF NOT EXISTS bookshop")
        row = conn.execute(
            "SELECT to_regclass('bookshop.orders'), to_regclass('bookshop.outbox')"
        ).fetchone()
        if row == (None, None):
            create_tables(conn)
            for book_id in PRICES:
                conn.execute("INSERT INTO stock (book_id, on_hand) VALUES (%s, 10)", (book_id,))
        elif row is None or None in row:
            raise SystemExit("the bookshop's tables are from an older version: use --reset")


def main() -> None:
    parser = argparse.ArgumentParser(description="The bookshop's order API on port 8000.")
    parser.add_argument("--reset", action="store_true", help="delete all orders and keys first")
    reset: bool = parser.parse_args().reset
    dsn = bookshop_dsn()
    prepare_database(dsn, reset=reset)
    with paystub_client() as paystub:
        uvicorn.run(create_app(dsn, CLIENTS, PRICES, paystub), host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
