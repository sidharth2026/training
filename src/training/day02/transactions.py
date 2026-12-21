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
    """Run `work` in one transaction at `isolation`; retry it whole on 40001 and 40P01.

    Both codes mean "this could not be done safely alongside the others; run it again"
    (reading 2.10). `work` is called again from the top on every attempt, so it must not keep
    anything it read in a failed attempt. Each retry is logged at INFO on this module's logger.
    """
    if conn.info.transaction_status != pq.TransactionStatus.IDLE:
        # SET TRANSACTION must be the first statement of a transaction, and a retry must be able
        # to roll back everything. Inside a transaction the caller opened, neither holds.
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
    """Run `work` in a SERIALIZABLE transaction and retry when the database asks for it."""
    return run_with_retry(conn, work, isolation="SERIALIZABLE", attempts=attempts)
