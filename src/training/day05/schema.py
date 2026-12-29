"""A5.2 · The tables behind the register, and the rights of the role that writes to it."""

from psycopg import sql

from training.day02.transactions import Conn

HEADS = """
CREATE TABLE IF NOT EXISTS register_heads (
    stream    text   PRIMARY KEY,
    seq       bigint NOT NULL,
    head_hash bytea  NOT NULL
)
"""

ENTRIES = """
CREATE TABLE IF NOT EXISTS register_entries (
    stream     text   NOT NULL,
    seq        bigint NOT NULL CHECK (seq >= 1),
    payload    jsonb  NOT NULL,
    prev_hash  bytea  NOT NULL,
    entry_hash bytea  NOT NULL,
    PRIMARY KEY (stream, seq)
)
"""

RIGHTS_OF_THE_WRITER = (
    "REVOKE ALL ON {heads}, {entries} FROM {role} CASCADE",
    "GRANT USAGE ON SCHEMA {schema} TO {role}",
    "GRANT SELECT, INSERT ON {heads}, {entries} TO {role}",
    "GRANT UPDATE (seq, head_hash) ON {heads} TO {role}",
)


def create_tables(conn: Conn) -> None:
    conn.execute(HEADS)
    conn.execute(ENTRIES)


def allow_writing(conn: Conn, role: str) -> None:
    current = conn.execute("SELECT current_schema()").fetchone()
    assert current is not None
    schema: str = current[0]
    for statement in RIGHTS_OF_THE_WRITER:
        conn.execute(
            sql.SQL(statement).format(
                schema=sql.Identifier(schema),
                heads=sql.Identifier(schema, "register_heads"),
                entries=sql.Identifier(schema, "register_entries"),
                role=sql.Identifier(role),
            )
        )
