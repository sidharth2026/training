"""A2.5 · A work queue: eight workers, 200 jobs."""

from dataclasses import dataclass

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from tests.day02.racing import release_together
from training.day02.jobs import Job, JobNotPending, claim_jobs, complete_job
from training.day02.transactions import Conn

JOBS = 200
WORKERS = 8
BATCH = 5


class WorkerCrashed(Exception):
    """Raised on purpose by a worker holding claimed jobs, so that its transaction rolls back."""


@dataclass(frozen=True)
class Shift:
    """What one worker did before the queue ran dry."""

    completed: list[int]  # jobs whose completion it committed
    dropped: list[int]  # jobs it claimed, then let go of by raising


@pytest.fixture
def job_ids(dsn: str) -> list[int]:
    """JOBS pending jobs, in id order."""
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "INSERT INTO jobs (payload) SELECT 'job ' || g FROM generate_series(1, %s) AS g"
            " RETURNING job_id",
            (JOBS,),
        ).fetchall()
    return sorted(row[0] for row in rows)


@pytest.fixture
def no_wait_dsn(dsn: str) -> str:
    """The test's DSN, for connections that fail with 55P03 rather than wait for a lock.

    1 ms is the shortest lock_timeout there is. A worker held up by another waits for that
    worker's whole transaction, so it would not get under it.
    """
    options = conninfo_to_dict(dsn)["options"]
    return make_conninfo(dsn, options=f"{options} -c lock_timeout=1ms")


def work_shift(conn: Conn, *, crash_once: bool) -> Shift:
    """Take batches until no job is left. With `crash_once`, the first batch fails part done."""
    completed: list[int] = []
    dropped: list[int] = []
    while True:
        jobs: list[Job] = []
        try:
            with conn.transaction():
                jobs = claim_jobs(conn, BATCH)
                for i, job in enumerate(jobs):
                    if crash_once and i == 1:
                        # jobs[0] is already marked done in this transaction. The rollback must
                        # undo that as well as the claim.
                        raise WorkerCrashed
                    complete_job(conn, job.job_id)
        except WorkerCrashed:
            crash_once = False  # restarted, the worker carries on
            dropped.extend(job.job_id for job in jobs)
            continue
        if not jobs:
            return Shift(completed, dropped)
        completed.extend(job.job_id for job in jobs)


@pytest.mark.parametrize("crashing", [0, WORKERS // 2], ids=["no_crashes", "half_crash_once"])
def test_eight_workers_complete_every_job_exactly_once(
    dsn: str, no_wait_dsn: str, job_ids: list[int], crashing: int
) -> None:
    def shift(conn: Conn, n: int) -> Shift:
        return work_shift(conn, crash_once=n < crashing)

    shifts = release_together(no_wait_dsn, WORKERS, shift)  # re-raises 55P03 if anyone waited

    print(f"[queue] {crashing} crashing: jobs per worker {[len(s.completed) for s in shifts]}")
    completed = sorted(job_id for s in shifts for job_id in s.completed)
    assert completed == job_ids  # each job once: none missed, none twice
    dropped = [job_id for s in shifts for job_id in s.dropped]
    assert len(dropped) == crashing * BATCH  # the crashes happened, each holding a full batch
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT count(*) FROM jobs WHERE done_at IS NULL").fetchone()
    assert row == (0,)


def test_a_claim_skips_jobs_another_worker_holds(no_wait_dsn: str, job_ids: list[int]) -> None:
    """Lab 2, part 7: B gets the next jobs at once, while A still holds the first ones."""
    with (
        psycopg.connect(no_wait_dsn) as a,
        psycopg.connect(no_wait_dsn) as b,
        a.transaction(),
    ):
        held = claim_jobs(a, 2)
        with b.transaction():
            taken = claim_jobs(b, 2)  # without SKIP LOCKED: waits for A, fails after 1 ms

    assert [job.job_id for job in held] == job_ids[:2]
    assert [job.job_id for job in taken] == job_ids[2:4]


def test_a_worker_that_raises_leaves_its_jobs_to_others(
    no_wait_dsn: str, job_ids: list[int]
) -> None:
    with psycopg.connect(no_wait_dsn) as a, psycopg.connect(no_wait_dsn) as b:
        with pytest.raises(WorkerCrashed), a.transaction():
            dropped = claim_jobs(a, 3)
            complete_job(a, dropped[0].job_id)
            raise WorkerCrashed

        # A's connection is still open: it is the rollback, not a disconnect, that let go.
        with b.transaction():
            taken = claim_jobs(b, 3)
            for job in taken:
                complete_job(b, job.job_id)

    assert [job.job_id for job in dropped] == job_ids[:3]
    assert taken == dropped  # including the one A had marked done before it raised


def test_an_empty_queue_gives_no_jobs(dsn: str) -> None:
    with psycopg.connect(dsn) as conn, conn.transaction():
        assert claim_jobs(conn, BATCH) == []


@pytest.mark.parametrize("autocommit", [False, True], ids=["implicit", "autocommit"])
def test_a_claim_outside_a_transaction_is_refused(
    dsn: str, job_ids: list[int], autocommit: bool
) -> None:
    with (
        psycopg.connect(dsn, autocommit=autocommit) as conn,
        pytest.raises(RuntimeError, match="open transaction"),
    ):
        claim_jobs(conn, 1)


def test_a_claim_at_repeatable_read_is_refused(dsn: str, job_ids: list[int]) -> None:
    with (
        psycopg.connect(dsn) as conn,
        pytest.raises(RuntimeError, match="READ COMMITTED"),
        conn.transaction(),
    ):
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        claim_jobs(conn, 1)


def test_a_claim_for_no_jobs_is_refused(dsn: str) -> None:
    with psycopg.connect(dsn) as conn, pytest.raises(ValueError):
        claim_jobs(conn, 0)


def test_a_job_is_completed_only_once(dsn: str, job_ids: list[int]) -> None:
    with psycopg.connect(dsn) as conn:
        with conn.transaction():
            complete_job(conn, job_ids[0])

        with pytest.raises(JobNotPending), conn.transaction():
            complete_job(conn, job_ids[0])
        with pytest.raises(JobNotPending), conn.transaction():
            complete_job(conn, job_ids[-1] + 1)

        row = conn.execute("SELECT count(*) FROM jobs WHERE done_at IS NOT NULL").fetchone()
    assert row == (1,)
