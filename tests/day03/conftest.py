"""A3.2 fixtures: every test gets a fresh schema that holds the two tables for POST /orders."""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo


@pytest.fixture(scope="session")
def base_dsn() -> str:
    dsn = os.environ.get("TRAINING_DSN")
    if not dsn:
        pytest.fail("TRAINING_DSN is not set")
    return dsn


@pytest.fixture
def dsn(base_dsn: str) -> Iterator[str]:
    from training.day03.schema import create_tables

    schema = f"test_{uuid.uuid4().hex[:12]}"
    scoped = make_conninfo(
        base_dsn,
        application_name=schema,
        options=f"-c search_path={schema} -c statement_timeout=10s",
    )
    with psycopg.connect(base_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            with psycopg.connect(scoped, autocommit=True) as conn:
                create_tables(conn)
            yield scoped
        finally:
            admin.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
                " WHERE application_name = %s",
                (schema,),
            )
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
