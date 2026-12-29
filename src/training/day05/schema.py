"""A5.2 and A5.3 · The tables behind the register, and the rights of the roles that use them."""

from typing import LiteralString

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

ANCHORS = """
CREATE TABLE IF NOT EXISTS register_anchors (
    anchor_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    stream    text   NOT NULL,
    seq       bigint NOT NULL,
    head_hash bytea  NOT NULL,
    at        text   NOT NULL,
    key_id    text   NOT NULL,
    signature bytea  NOT NULL
)
"""

NOTHING_BUT_THE_SCHEMA = (
    "REVOKE ALL ON {heads}, {entries}, {anchors} FROM {role} CASCADE",
    "GRANT USAGE ON SCHEMA {schema} TO {role}",
)

RIGHTS_OF_THE_WRITER = (
    *NOTHING_BUT_THE_SCHEMA,
    "GRANT SELECT, INSERT ON {heads}, {entries} TO {role}",
    "GRANT UPDATE (seq, head_hash) ON {heads} TO {role}",
)

RIGHTS_OF_THE_ANCHORER = (
    *NOTHING_BUT_THE_SCHEMA,
    "GRANT SELECT ON {heads}, {entries}, {anchors} TO {role}",
    "GRANT INSERT (stream, seq, head_hash, at, key_id, signature) ON {anchors} TO {role}",
)


def create_tables(conn: Conn) -> None:
    conn.execute(HEADS)
    conn.execute(ENTRIES)
    conn.execute(ANCHORS)


def allow_writing(conn: Conn, role: str) -> None:
    _give_rights(conn, role, RIGHTS_OF_THE_WRITER)


def allow_anchoring(conn: Conn, role: str) -> None:
    _give_rights(conn, role, RIGHTS_OF_THE_ANCHORER)


def _give_rights(conn: Conn, role: str, statements: tuple[LiteralString, ...]) -> None:
    current = conn.execute("SELECT current_schema()").fetchone()
    assert current is not None
    schema: str = current[0]
    for statement in statements:
        conn.execute(
            sql.SQL(statement).format(
                schema=sql.Identifier(schema),
                heads=sql.Identifier(schema, "register_heads"),
                entries=sql.Identifier(schema, "register_entries"),
                anchors=sql.Identifier(schema, "register_anchors"),
                role=sql.Identifier(role),
            )
        )
