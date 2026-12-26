"""A4.3 · Settle holds whose lease has ended: uv run python -m training.day04.sweeper"""

from collections import Counter
from dataclasses import dataclass
from typing import Final, Literal

import psycopg
from psycopg.pq import TransactionStatus

from training.day02.transactions import Conn
from training.day04.config import concerts_dsn

MAX_BATCH: Final = 1000

SWEEP: Final = """
WITH due AS (
    SELECT hold_id
      FROM holds
     WHERE state = 'held'
       AND expires_at <= now()
     ORDER BY expires_at
     LIMIT %s
       FOR UPDATE SKIP LOCKED
), swept AS (
    UPDATE holds AS h
       SET state = CASE WHEN h.payment_started_at IS NULL THEN 'released' ELSE 'in_doubt' END,
           resolved_at = CASE WHEN h.payment_started_at IS NULL THEN clock_timestamp() END,
           evidence = CASE WHEN h.payment_started_at IS NULL
                           THEN 'the lease ended and no payment was started' END
      FROM due
     WHERE h.hold_id = due.hold_id
    RETURNING h.hold_id, h.request_id, h.state
), opened AS (
    INSERT INTO reconciliations (hold_id, request_id, reason)
    SELECT hold_id, request_id, 'lease expired with payment outcome unknown'
      FROM swept
     WHERE state = 'in_doubt'
)
SELECT hold_id, request_id, state FROM swept
"""


@dataclass(frozen=True, slots=True)
class Swept:
    hold_id: int
    request_id: str
    state: Literal["released", "in_doubt"]


@dataclass(frozen=True, slots=True)
class Report:
    released: int
    in_doubt: int


def sweep(conn: Conn, batch: int = 100) -> list[Swept]:
    _check_batch(batch)
    if not conn.autocommit or conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("sweep needs an autocommit connection with no transaction open")
    return [Swept(*row) for row in conn.execute(SWEEP, (batch,)).fetchall()]


def run(dsn: str, *, batch: int = 100) -> Report:
    _check_batch(batch)
    settled: Counter[str] = Counter()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SET default_transaction_isolation TO 'read committed'")
        while True:
            swept = sweep(conn, batch)
            settled.update(hold.state for hold in swept)
            if len(swept) < batch:
                return Report(released=settled["released"], in_doubt=settled["in_doubt"])


def _check_batch(batch: int) -> None:
    if not 1 <= batch <= MAX_BATCH:
        raise ValueError(f"the batch must be 1 to {MAX_BATCH} holds, not {batch}")


def main() -> None:
    report = run(concerts_dsn())
    print(f"released {report.released}, in doubt {report.in_doubt}")


if __name__ == "__main__":
    main()
