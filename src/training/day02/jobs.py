"""A2.5 · A work queue."""

from dataclasses import dataclass

from psycopg import pq

from training.day02.transactions import Conn


@dataclass(frozen=True)
class Job:
    job_id: int
    payload: str


class JobNotPending(LookupError):
    pass


def claim_jobs(conn: Conn, n: int) -> list[Job]:
    if n < 1:
        raise ValueError(f"n must be at least 1, not {n}")
    if conn.info.transaction_status != pq.TransactionStatus.INTRANS:
        raise RuntimeError("claim_jobs needs an open transaction: the claim lasts as long as it")
    row = conn.execute("SHOW transaction_isolation").fetchone()
    level = row[0] if row else None
    if level != "read committed":
        raise RuntimeError(f"claim_jobs needs READ COMMITTED, not {level}")
    rows = conn.execute(
        "SELECT job_id, payload FROM jobs WHERE done_at IS NULL"
        " ORDER BY job_id LIMIT %s FOR UPDATE SKIP LOCKED",
        (n,),
    ).fetchall()
    return [Job(job_id, payload) for job_id, payload in rows]


def complete_job(conn: Conn, job_id: int) -> None:
    row = conn.execute(
        "UPDATE jobs SET done_at = now() WHERE job_id = %s AND done_at IS NULL RETURNING job_id",
        (job_id,),
    ).fetchone()
    if row is None:
        raise JobNotPending(f"job {job_id} does not exist or is already done")
