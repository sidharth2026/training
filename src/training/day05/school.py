"""A5.2 · The register by hand: uv run python -m training.day05.school append|verify ..."""

import argparse
import os
import sys

import psycopg
from psycopg.conninfo import make_conninfo

from training.day05.canonical import normalise_text
from training.day05.register import (
    ChainBroken,
    Head,
    UnknownStream,
    append,
    verify,
    verify_all,
)
from training.day05.schema import allow_writing, create_tables

WRITER = "register_writer"


def school_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=school")


def prepare_database(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS school")
        create_tables(conn)
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (WRITER,)).fetchone() is None:
            conn.execute("CREATE ROLE register_writer NOLOGIN")
        allow_writing(conn, WRITER)


def add_mark(dsn: str, school_class: str, student: str, marks: int) -> int:
    stream = str(normalise_text(school_class))
    payload = normalise_text({"student": student, "marks": marks})
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET ROLE register_writer")
        try:
            head = append(conn, stream, payload)
        except ChainBroken as broken:
            print(f"NOT SAVED, the register is BROKEN: {broken}")
            return 1
    print(f"{stream}, entry {head.seq}: {head.entry_hash.hex()}")
    return 0


def check(dsn: str, school_class: str | None) -> int:
    results: dict[str, Head | ChainBroken] = {}
    with psycopg.connect(dsn, autocommit=True) as conn:
        if school_class is None:
            results = verify_all(conn)
        else:
            stream = str(normalise_text(school_class))
            try:
                results[stream] = verify(conn, stream)
            except ChainBroken as broken:
                results[stream] = broken
            except UnknownStream:
                pass
    if not results:
        print("nothing to check")
        return 2
    for stream, result in results.items():
        match result:
            case Head(seq, entry_hash):
                print(f"{stream}: verified, {seq} entries, head {entry_hash.hex()}")
            case ChainBroken():
                print(f"BROKEN: {result}")
    return 1 if any(isinstance(result, ChainBroken) for result in results.values()) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="A school's register of exam marks.")
    commands = parser.add_subparsers(dest="command", required=True)
    adding = commands.add_parser("append", help="add one mark")
    adding.add_argument("school_class")
    adding.add_argument("student")
    adding.add_argument("marks", type=int)
    checking = commands.add_parser("verify", help="check one class, or all of them")
    checking.add_argument("school_class", nargs="?")
    options = parser.parse_args()
    dsn = school_dsn()
    prepare_database(dsn)
    if options.command == "append":
        return add_mark(dsn, options.school_class, options.student, options.marks)
    return check(dsn, options.school_class)


if __name__ == "__main__":
    sys.exit(main())
