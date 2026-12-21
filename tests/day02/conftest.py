"""Day 2 fixtures: every test gets its own fresh schema in the training database."""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from training.day02.schema import create_tables


@pytest.fixture(scope="session")
def base_dsn() -> str:
    """The training database, from TRAINING_DSN."""
    dsn = os.environ.get("TRAINING_DSN")
    if not dsn:
        pytest.fail("TRAINING_DSN is not set: see 'Prove the setup works' in the handbook")
    return dsn


@pytest.fixture
def dsn(base_dsn: str) -> Iterator[str]:
    """A DSN whose connections see only a fresh schema holding the day 2 tables.

    The schema is put on the search_path of every connection opened with this DSN, including
    the ones a test opens in its own threads. It is dropped when the test ends.
    """
    schema = f"test_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(base_dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        scoped = make_conninfo(base_dsn, options=f"-c search_path={schema}")
        with psycopg.connect(scoped, autocommit=True) as conn:
            create_tables(conn)
        yield scoped
    finally:
        with psycopg.connect(base_dsn, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
