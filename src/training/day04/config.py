"""A4.2 and A4.3 · Settings for running the ticket shop and its jobs by hand."""

import os

from psycopg.conninfo import make_conninfo


def concerts_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=concerts")
