"""A2.5 · A work queue.

Many workers take jobs from one table. A worker claims a batch with `claim_jobs`, does each job
and marks it with `complete_job`, all in one transaction:

    with conn.transaction():
        for job in claim_jobs(conn, 5):
            do_the_work(job)
            complete_job(conn, job.job_id)

The claim is the row lock `FOR UPDATE` takes, and nothing else. `SKIP LOCKED` makes other
workers pass over locked rows instead of waiting for them (reading 2.6), so no worker ever waits
on another. The lock lasts until the transaction ends. If it commits, the jobs are done. If the
worker raises, the transaction rolls back: the jobs are pending again, and claimable by the next
worker that looks. There is no "claimed" flag that a crashed worker could leave set.

What this cannot give is exactly-once work. A worker that does a job and then fails before its
commit has done the work, but the job will be done again. The record of completion is
exactly-once; anything the work does outside this transaction is at-least-once (day 3).
"""

from dataclasses import dataclass

from psycopg import pq

from training.day02.transactions import Conn


@dataclass(frozen=True)
class Job:
    """A pending job, as claimed."""

    job_id: int
    payload: str


class JobNotPending(LookupError):
    """There is no such job, or it is already done."""


def claim_jobs(conn: Conn, n: int) -> list[Job]:
    """Claim up to `n` pending jobs, oldest first, skipping any another worker holds.

    Returns an empty list when no unclaimed job is pending. Never waits for another worker's
    lock. The jobs stay claimed until the caller's transaction ends, so it must be called inside
    one, at READ COMMITTED. RuntimeError otherwise.
    """
    if n < 1:
        raise ValueError(f"n must be at least 1, not {n}")
    if conn.info.transaction_status != pq.TransactionStatus.INTRANS:
        # Outside a transaction the lock would end with this statement, and the claim with it.
        raise RuntimeError("claim_jobs needs an open transaction: the claim lasts as long as it")
    row = conn.execute("SHOW transaction_isolation").fetchone()
    level = row[0] if row else None
    if level != "read committed":
        # READ COMMITTED re-checks `done_at IS NULL` against a row another worker has just
        # finished, and skips it. REPEATABLE READ refuses with 40001 instead.
        raise RuntimeError(f"claim_jobs needs READ COMMITTED, not {level}")
    rows = conn.execute(
        "SELECT job_id, payload FROM jobs WHERE done_at IS NULL"
        " ORDER BY job_id LIMIT %s FOR UPDATE SKIP LOCKED",
        (n,),
    ).fetchall()
    return [Job(job_id, payload) for job_id, payload in rows]


def complete_job(conn: Conn, job_id: int) -> None:
    """Mark a job done. Call it in the transaction that claimed the job.

    The update is conditional, as in `buy_atomic`: a job already done is refused with
    JobNotPending rather than done twice, whoever claimed it.
    """
    row = conn.execute(
        "UPDATE jobs SET done_at = now() WHERE job_id = %s AND done_at IS NULL RETURNING job_id",
        (job_id,),
    ).fetchone()
    if row is None:
        raise JobNotPending(f"job {job_id} does not exist or is already done")
