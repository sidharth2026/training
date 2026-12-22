"""A2.7 · Read the locks."""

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
    pid: int
    session: str
    kind: str
    target: str
    owner: int | None
    mode: str
    granted: bool
    blocked_by: list[int]
    waiting_on: str | None


def read_locks(conn: Conn, pids: Sequence[int]) -> list[Lock]:
    rows = conn.execute(_LOCKS, (list(pids),)).fetchall()
    return [Lock(*row) for row in rows]
