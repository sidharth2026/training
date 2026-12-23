"""A3.3 · Start the bookshop by hand: uv run python -m training.day03.shop [--reset]"""

import argparse
import os

import httpx
import psycopg
import uvicorn
from psycopg.conninfo import make_conninfo

from training.day03.checkout import create_app
from training.day03.schema import create_tables

CLIENTS = {"test-token": "demo"}
PRICES = {"sicp-2e": 149_900, "taocp-1": 499_900}


def bookshop_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=bookshop")


def paystub_client() -> httpx.Client:
    url = os.environ.get("PAYSTUB_URL", "http://127.0.0.1:8100")
    return httpx.Client(base_url=url, timeout=httpx.Timeout(2.0, connect=0.5))


def prepare_database(dsn: str, *, reset: bool) -> None:
    with psycopg.connect(dsn) as conn:
        if reset:
            conn.execute("DROP SCHEMA IF EXISTS bookshop CASCADE")
        conn.execute("CREATE SCHEMA IF NOT EXISTS bookshop")
        if conn.execute("SELECT to_regclass('bookshop.orders')").fetchone() == (None,):
            create_tables(conn)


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
