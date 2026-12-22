"""Transaction helpers shared by the day 2 exercises."""

import logging
import random
import time
from collections.abc import Callable
from typing import Final, Literal

from psycopg import Connection, errors, pq
from psycopg.rows import TupleRow

type Conn = Connection[TupleRow]
type Isolation = Literal["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]

log = logging.getLogger(__name__)

_SET_ISOLATION: Final[dict[Isolation, str]] = {
    "READ COMMITTED": "SET TRANSACTION ISOLATION LEVEL READ COMMITTED",
    "REPEATABLE READ": "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ",
    "SERIALIZABLE": "SET TRANSACTION ISOLATION LEVEL SERIALIZABLE",
}


def run_with_retry[T](
    conn: Conn, work: Callable[[Conn], T], *, isolation: Isolation, attempts: int = 8
) -> T:
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        raise RuntimeError("run_with_retry needs a connection with no transaction open")
    for attempt in range(attempts):
        try:
            with conn.transaction():
                conn.execute(_SET_ISOLATION[isolation])
                return work(conn)
        except (errors.SerializationFailure, errors.DeadlockDetected) as exc:
            if attempt == attempts - 1:
                raise
            log.info(
                "transaction retry %d of %d (SQLSTATE %s)", attempt + 1, attempts - 1, exc.sqlstate
            )
            time.sleep(random.uniform(0.0, 0.01 * 2**attempt))
    raise AssertionError("unreachable")


def run_serializable[T](conn: Conn, work: Callable[[Conn], T], *, attempts: int = 8) -> T:
    return run_with_retry(conn, work, isolation="SERIALIZABLE", attempts=attempts)
