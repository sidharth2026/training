"""A5.2 fixtures: every test gets a fresh schema that holds the tables of the register."""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from training.day02.transactions import Conn


@pytest.fixture(scope="session")
def base_dsn() -> str:
    dsn = os.environ.get("TRAINING_DSN")
    if not dsn:
        pytest.fail("TRAINING_DSN is not set")
    return dsn


@pytest.fixture(scope="session")
def admin(base_dsn: str) -> Iterator[Conn]:
    options = "-c statement_timeout=20s -c synchronous_commit=off"
    with psycopg.connect(base_dsn, autocommit=True, options=options) as admin:
        yield admin


@pytest.fixture
def roles(admin: Conn) -> Iterator[list[str]]:
    names: list[str] = []
    yield names
    for name in names:
        admin.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(name)))
        admin.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(name)))


@pytest.fixture
def dsn(base_dsn: str, admin: Conn, roles: list[str]) -> Iterator[str]:
    from training.day05.schema import create_tables

    name = f"test-{uuid.uuid4().hex[:12]}"
    schema = sql.Identifier(name)
    admin.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
    try:
        with admin.transaction():
            admin.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
            create_tables(admin)
        yield make_conninfo(
            base_dsn,
            application_name=name,
            options=f'-c search_path="{name}" -c statement_timeout=10s -c synchronous_commit=off',
        )
    finally:
        admin.execute(
            "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity"
            " WHERE application_name = %s",
            (name,),
        )
        admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.fixture
def conn(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn) as conn:
        yield conn


@pytest.fixture
def observer(dsn: str) -> Iterator[Conn]:
    with psycopg.connect(dsn, autocommit=True) as conn:
        yield conn


@pytest.fixture
def role(observer: Conn, roles: list[str]) -> str:
    name = f"Test-writer-{uuid.uuid4().hex[:12]}"
    observer.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(name)))
    roles.append(name)
    return name


@pytest.fixture
def writer(dsn: str, observer: Conn, role: str) -> Iterator[Conn]:
    from training.day05.schema import allow_writing

    allow_writing(observer, role)
    options = f"{conninfo_to_dict(dsn)['options']} -c role={role}"
    with psycopg.connect(dsn, options=options, autocommit=True) as conn:
        yield conn
