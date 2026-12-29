"""A5.2 to A5.7 · The register by hand: uv run python -m training.day05.school --help"""

import argparse
import os
import sys
from datetime import timedelta
from pathlib import Path

import psycopg
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from psycopg import sql
from psycopg.conninfo import make_conninfo

from training.day05.anchors import (
    PRIVATE_KEY,
    PUBLIC_KEYS,
    Anchor,
    Checked,
    anchor_all,
    anchors_in,
    check_all,
    in_utc,
    public_keys_from_environment,
    read_witness,
    signer_from_environment,
    utc_now,
    write_witness,
)
from training.day05.canonical import normalise_text
from training.day05.export import CannotExport, export_to_file
from training.day05.locked_store import LockedStore, store_from_environment
from training.day05.register import ChainBroken, append, verify_all
from training.day05.schema import allow_anchoring, allow_writing, create_tables
from training.day05.trusted_keys import OVERLAP, TrustedKey, counts_at

WRITER = "register_writer"
ANCHORER = "register_anchorer"
BUCKET = "school-anchors"
KEEP_FOR = timedelta(days=1)


def school_dsn() -> str:
    return make_conninfo(os.environ["TRAINING_DSN"], options="-c search_path=school")


def prepare_database(dsn: str) -> None:
    with psycopg.connect(dsn) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS school")
        create_tables(conn)
        for role in (WRITER, ANCHORER):
            known = conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone()
            if known is None:
                conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
        allow_writing(conn, WRITER)
        allow_anchoring(conn, ANCHORER)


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


def new_key() -> int:
    key = Ed25519PrivateKey.generate()
    print(f"export {PRIVATE_KEY}={key.private_bytes_raw().hex()}")
    print(f"export {PUBLIC_KEYS}={key.public_key().public_bytes_raw().hex()}")
    return 0


def rotate_key() -> int:
    now = utc_now()
    listed = []
    for key in public_keys_from_environment().values():
        first = key.valid_from if isinstance(key, TrustedKey) else None
        last = key.valid_until if isinstance(key, TrustedKey) else None
        if counts_at(key, now):
            last = min(last or now + OVERLAP, now + OVERLAP)
        period = f"{in_utc(first) if first else ''}/{in_utc(last) if last else ''}"
        listed.append(f"{key.public_bytes_raw().hex()}@{period}")
    new = Ed25519PrivateKey.generate()
    listed.append(f"{new.public_key().public_bytes_raw().hex()}@{in_utc(now)}/")
    print(f"export {PRIVATE_KEY}={new.private_bytes_raw().hex()}")
    print(f"export {PUBLIC_KEYS}={','.join(listed)}")
    return 0


def anchor(
    dsn: str,
    witness: Path | None,
    store: LockedStore | None,
    *,
    is_new: bool,
    is_new_store: bool,
) -> int:
    signer = signer_from_environment()
    keys = public_keys_from_environment()
    elsewhere: list[Anchor] = [] if witness is None or is_new else read_witness(witness)
    if witness is not None and is_new and witness.exists():
        raise ValueError(f"{witness} exists already; use it with --witness")
    if store is not None:
        if is_new_store:
            store.create()
        else:
            elsewhere += store.read()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET ROLE register_anchorer")
        run = anchor_all(conn, signer, keys, elsewhere=elsewhere)
    if witness is not None:
        write_witness(witness, run.good)
    if store is not None:
        store.write(run.good)
    for made in run.made:
        print(f"{made.stream}: anchored at entry {made.seq}, {made.at}")
    for broken in run.refused.values():
        print(f"NOT ANCHORED, BROKEN: {broken}")
    if not run.made and not run.refused:
        print("nothing new to anchor")
    return 1 if run.refused else 0


def check(dsn: str, school_class: str | None, witness: Path | None, *, with_store: bool) -> int:
    results: dict[str, Checked | ChainBroken] = {}
    problem = None
    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            keys = public_keys_from_environment()
            elsewhere = [] if witness is None else read_witness(witness)
            if with_store:
                elsewhere += store_from_environment(BUCKET, KEEP_FOR).read()
        except (ValueError, OSError) as error:
            problem = f"COULD NOT CHECK the anchors: {error}"
            for stream, head in verify_all(conn).items():
                results[stream] = head if isinstance(head, ChainBroken) else Checked(head, 0)
        else:
            results = check_all(conn, [*anchors_in(conn), *elsewhere], keys)
    if school_class is not None:
        wanted = str(normalise_text(school_class))
        results = {stream: found for stream, found in results.items() if stream == wanted}
    for stream, found in results.items():
        if isinstance(found, ChainBroken):
            print(f"BROKEN: {found}")
        elif problem is None:
            note = ", but only by a key that has ended" if found.relies_on_a_retired_key else ""
            print(
                f"{stream}: verified, {found.head.seq} entries,"
                f" {found.anchored} of them anchored{note}"
            )
        else:
            print(f"{stream}: consistent with itself, {found.head.seq} entries")
    if any(isinstance(found, ChainBroken) for found in results.values()):
        return 1
    if problem is not None or not results:
        print(problem or "nothing to check")
        return 2
    return 0


def export(dsn: str, path: Path) -> int:
    with psycopg.connect(dsn, autocommit=True) as conn:
        try:
            export_to_file(conn, path)
        except (CannotExport, OSError) as error:
            print(f"NOT EXPORTED: {error}")
            return 1
    print(f"exported to {path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="A school's register of exam marks.")
    commands = parser.add_subparsers(dest="command", required=True)
    adding = commands.add_parser("append", help="add one mark")
    adding.add_argument("school_class")
    adding.add_argument("student")
    adding.add_argument("marks", type=int)
    commands.add_parser("new-key", help="print a new pair of keys, and store nothing")
    commands.add_parser("rotate-key", help="print a new pair, and an end for the old keys")
    anchoring = commands.add_parser("anchor", help="sign where every class stands")
    where = anchoring.add_mutually_exclusive_group()
    where.add_argument("--witness", type=Path, metavar="FILE", help="also write to this file")
    where.add_argument("--new-witness", type=Path, metavar="FILE", help="begin such a file")
    stores = anchoring.add_mutually_exclusive_group()
    stores.add_argument("--store", action="store_true", help="also write to the object store")
    stores.add_argument("--new-store", action="store_true", help="begin such a store")
    checking = commands.add_parser("verify", help="check one class, or all of them")
    checking.add_argument("school_class", nargs="?")
    checking.add_argument("--witness", type=Path, metavar="FILE", help="also use these anchors")
    checking.add_argument("--store", action="store_true", help="also use the object store")
    exporting = commands.add_parser("export", help="write a file that others can check")
    exporting.add_argument("file", type=Path)
    options = parser.parse_args()
    if options.command == "new-key":
        return new_key()
    if options.command == "rotate-key":
        try:
            return rotate_key()
        except ValueError as error:
            print(f"NOT CHANGED: {error}", file=sys.stderr)
            return 2
    dsn = school_dsn()
    prepare_database(dsn)
    if options.command == "append":
        return add_mark(dsn, options.school_class, options.student, options.marks)
    if options.command == "export":
        return export(dsn, options.file)
    if options.command == "verify":
        return check(dsn, options.school_class, options.witness, with_store=options.store)
    try:
        is_new = options.new_witness is not None
        uses_store = options.store or options.new_store
        return anchor(
            dsn,
            options.new_witness or options.witness,
            store_from_environment(BUCKET, KEEP_FOR) if uses_store else None,
            is_new=is_new,
            is_new_store=options.new_store,
        )
    except (ValueError, OSError) as error:
        print(f"NOT ANCHORED: {error}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
