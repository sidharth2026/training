"""A2.7 · Read the locks.

`read_locks` joins `pg_locks` (one row per lock held or wanted) to `pg_stat_activity` (one row
per session), for the sessions asked about. Each row says who holds or wants what, in which
mode, and, for a session that is waiting, whom it waits for.

A row lock taken by `FOR UPDATE` or `UPDATE` does not appear in `pg_locks` as such. It is
written into the row itself, as the locking transaction's id. A session that wants the row
finds that id and waits for that transaction to end: in `pg_locks` the wait shows as a request
for a ShareLock on the holder's transaction id, which every transaction holds in ExclusiveLock
mode on itself until it ends.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from training.day02.transactions import Conn

_LOCKS = """
SELECT l.pid,
       a.application_name,
       l.locktype,
       CASE l.locktype
           WHEN 'relation' THEN l.relation::regclass::text
           WHEN 'tuple' THEN l.relation::regclass || ' (' || l.page || ',' || l.tuple || ')'
           WHEN 'transactionid' THEN l.transactionid::text
           WHEN 'virtualxid' THEN l.virtualxid
           ELSE l.locktype
       END AS target,
       (SELECT o.pid FROM pg_stat_activity AS o WHERE o.backend_xid = l.transactionid) AS owner,
       l.mode,
       l.granted,
       pg_blocking_pids(l.pid) AS blocked_by,
       a.wait_event_type || ':' || a.wait_event AS waiting_on
FROM pg_locks AS l
JOIN pg_stat_activity AS a USING (pid)
WHERE l.pid = ANY(%s)
ORDER BY l.pid, l.granted DESC, l.locktype, target
"""


@dataclass(frozen=True)
class Lock:
    """One row of `pg_locks`, with what `pg_stat_activity` says about its session."""

    pid: int
    session: str  # application_name of the session holding or wanting the lock
    kind: str  # locktype: relation, tuple, transactionid, virtualxid, ...
    target: str  # a table or index name, "table (page,item)", or a transaction id
    owner: int | None  # for a transactionid lock, the pid whose transaction that is
    mode: str
    granted: bool  # False: the session is waiting for this lock
    blocked_by: list[int]  # the pids this lock's session is waiting for, if any
    waiting_on: str | None  # the session's wait, for example "Lock:transactionid"


def read_locks(conn: Conn, pids: Sequence[int]) -> list[Lock]:
    """Every lock held or wanted by the sessions `pids`, holders before waiters per session."""
    rows = conn.execute(_LOCKS, (list(pids),)).fetchall()
    return [Lock(*row) for row in rows]
