"""A5.4 · Write the register to a file that somebody else can check."""

import json
import os
import re
import uuid
from pathlib import Path
from typing import BinaryIO, Final

from training.day02.transactions import Conn, run_with_retry
from training.day05.anchors import READ_ANCHORS, Anchor
from training.day05.canonical import JsonValue, NotCanonicalisable, canonical_json
from training.day05.register import USE_OUR_OWN_TABLES, stored_entries

FIRST_LINE: Final = b"register-export 1\n"

FIND_STREAMS_WITH_ENTRIES: Final = "SELECT DISTINCT stream FROM register_entries"

_KEY_ID = re.compile(r"[0-9a-f]{16}")


class CannotExport(Exception):
    def __init__(self, stream: str, seq: int, reason: str) -> None:
        super().__init__(f"{stream}, entry {seq}: {reason}")
        self.stream = stream
        self.seq = seq


def export_register(conn: Conn, target: BinaryIO) -> None:
    def work(conn: Conn) -> None:
        conn.execute(USE_OUR_OWN_TABLES)
        target.write(FIRST_LINE)
        entries = _write_entries(conn, target)
        anchors = _write_anchors(conn, target)
        target.write(f"end {entries} {anchors}\n".encode())

    run_with_retry(conn, work, isolation="REPEATABLE READ", attempts=1)


def export_to_file(conn: Conn, path: Path) -> None:
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as file:
            export_register(conn, file)
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _write_entries(conn: Conn, target: BinaryIO) -> int:
    streams = [stream for (stream,) in conn.execute(FIND_STREAMS_WITH_ENTRIES)]
    written = 0
    for stream in sorted(streams, key=str.encode):
        for entry in stored_entries(conn, stream):
            try:
                payload: JsonValue = json.loads(entry.payload)
                content = canonical_json(
                    {
                        "stream": stream,
                        "seq": entry.seq,
                        "prev": entry.prev_hash.hex(),
                        "payload": payload,
                    }
                )
            except (NotCanonicalisable, ValueError, RecursionError):
                raise CannotExport(stream, entry.seq, "has no canonical form") from None
            target.write(b"entry %s %s\n" % (entry.entry_hash.hex().encode(), content))
            written += 1
    return written


def _write_anchors(conn: Conn, target: BinaryIO) -> int:
    anchors = [Anchor(*row) for row in conn.execute(READ_ANCHORS)]
    for anchor in sorted(anchors, key=_place):
        if _KEY_ID.fullmatch(anchor.key_id) is None:
            raise CannotExport(anchor.stream, anchor.seq, "its anchor has an impossible key id")
        try:
            statement = canonical_json(
                {
                    "stream": anchor.stream,
                    "seq": anchor.seq,
                    "head": anchor.head_hash.hex(),
                    "at": anchor.at,
                }
            )
        except NotCanonicalisable:
            raise CannotExport(
                anchor.stream, anchor.seq, "its anchor has no canonical form"
            ) from None
        signature = anchor.signature.hex().encode()
        target.write(b"anchor %s %s %s\n" % (anchor.key_id.encode(), signature, statement))
    return len(anchors)


def _place(anchor: Anchor) -> tuple[bytes, int, bytes, bytes, bytes, bytes]:
    return (
        anchor.stream.encode(),
        anchor.seq,
        anchor.at.encode(),
        anchor.key_id.encode(),
        anchor.head_hash,
        anchor.signature,
    )
