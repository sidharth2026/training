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
    pass


@dataclass(frozen=True)
class Shift:
    completed: list[int]
    dropped: list[int]


@pytest.fixture
def job_ids(dsn: str) -> list[int]:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(
            "INSERT INTO jobs (payload) SELECT 'job ' || g FROM generate_series(1, %s) AS g"
            " RETURNING job_id",
            (JOBS,),
        ).fetchall()
    return sorted(row[0] for row in rows)


@pytest.fixture
def no_wait_dsn(dsn: str) -> str:
    options = conninfo_to_dict(dsn)["options"]
    return make_conninfo(dsn, options=f"{options} -c lock_timeout=1ms")


def work_shift(conn: Conn, *, crash_once: bool) -> Shift:
    completed: list[int] = []
    dropped: list[int] = []
    while True:
        jobs: list[Job] = []
        try:
            with conn.transaction():
                jobs = claim_jobs(conn, BATCH)
                for i, job in enumerate(jobs):
                    if crash_once and i == 1:
                        raise WorkerCrashed
                    complete_job(conn, job.job_id)
        except WorkerCrashed:
            crash_once = False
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

    shifts = release_together(no_wait_dsn, WORKERS, shift)

    print(f"[queue] {crashing} crashing: jobs per worker {[len(s.completed) for s in shifts]}")
    completed = sorted(job_id for s in shifts for job_id in s.completed)
    assert completed == job_ids
    dropped = [job_id for s in shifts for job_id in s.dropped]
    assert len(dropped) == crashing * BATCH
    with psycopg.connect(dsn) as conn:
        row = conn.execute("SELECT count(*) FROM jobs WHERE done_at IS NULL").fetchone()
    assert row == (0,)


def test_a_claim_skips_jobs_another_worker_holds(no_wait_dsn: str, job_ids: list[int]) -> None:
    with (
        psycopg.connect(no_wait_dsn) as a,
        psycopg.connect(no_wait_dsn) as b,
        a.transaction(),
    ):
        held = claim_jobs(a, 2)
        with b.transaction():
            taken = claim_jobs(b, 2)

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

        with b.transaction():
            taken = claim_jobs(b, 3)
            for job in taken:
                complete_job(b, job.job_id)

    assert [job.job_id for job in dropped] == job_ids[:3]
    assert taken == dropped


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
