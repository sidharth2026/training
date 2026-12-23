"""A3.3 to A3.6 · Settings for running the bookshop by hand."""

import os

import httpx
from psycopg.conninfo import make_conninfo


def bookshop_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=bookshop")


def paystub_client() -> httpx.Client:
    url = os.environ.get("PAYSTUB_URL", "http://127.0.0.1:8100")
    return httpx.Client(base_url=url, timeout=httpx.Timeout(2.0, connect=0.5))
