"""Release many workers against the database at the same instant (reading 2.11)."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import psycopg

from training.day02.transactions import Conn


def release_together[T](dsn: str, workers: int, work: Callable[[Conn, int], T]) -> list[T]:
    """Run `work(conn, n)` for every n in range(workers), all released at the same instant.

    Each worker has its own connection: one connection per thread. An exception in a worker is
    re-raised here, and a start that cannot complete fails after 30 seconds instead of hanging.
    """
    start = threading.Barrier(workers, timeout=30)

    def run(n: int) -> T:
        with psycopg.connect(dsn) as conn:
            start.wait()  # everyone leaves the line together
            return work(conn, n)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(run, range(workers)))
