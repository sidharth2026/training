# Day 2 · Transactions, isolation and locks
Part 1: both terminals print UPDATE 1, both commits succeed, and 2 buyers get the last seat. BEGIN doesn't protect anything. Default PSQL isolation level, a transaction doesn't stop another one from reading same value and acting on it. The check constraint didn't catch it, because 100 is a valid value. The bug works because of the stale read, and no constraint can see that.

Part 2: 2nd terminal waits. An update locks the row until terminal 1 trnx ends. When 2nd terminal wakes up, it doesn't fail. It checks if sold < capacity against 1st terminal new committed row and quietly updates nothing. The sold out comes as 0 rows not an exception. The code will have to look at the row count of sold out.

Part 3: SELECT can block. FOR UPDATE turns a read into something that takes a lock. A SELECT in 2nd terminal would still return at once. Readsdon't wait for writes. NOWAIT fails instantly instead of queuing, so you get to decide what to do rather than hang. I had typed BEGIN in terminal 2 before step 2 and the NOWAIT error aborted terminal 2s trnx. I had to run ROLLBACK in terminal 2 first. 

Part 4: Terminal 1 sees 0 even after terminal 2 change is committed. Under REPEATABLE READ, A reads a frozen snapshot. That snapshot is taken at the transaction's first statement, not at BEGIN. Error comes when terminal 1 writes, not when it reads. It doesn't let terminal 1 overwrite a change it couldn't see. So it errors out rather than having a silent error like in part 1.

Part 5: READABLE READ stopped Part 4 but lets this through. Both commit cleanly, and nobody is left on duty. Nothing conflicted at the row level: each transaction updated a different row. The broken rule ("at least one on duty") lives across rows, and snapshot isolation only notices two writes to the same row. SERIALIZABLE catches it even though no row was touched twice. It tracks what each transaction read, not just what it wrote. Depending on timing, the error can appear at Bs UPDATE or at its COMMIT. 

Part 6: SET sold = sold changes nothing but still locks the row. Any UPDATE takes the lock, even one that writes the same value back. There's a pause of a second because of deadlock_timeout. The database settles it by aborting one trnx entirely, not just the statement that was waiting. The other one carries on as if nothing happened.

Part 7: Terminal 2 doesn't wait. It skips the rows terminal 1 has locked, as if they weren't there, and get jobs 3 and 4. The LIMIT 2 counts only the rows left after skipping. Your answer now depends on who else is running at that moment. That's exactly what a work queue needs, and exactly wrong for anything like a count or a balance.

## Learned

## Surprised

## Still unclear

## A2.1 · Serialization failures per version

50 buyers, 10 seats, every buyer released at the same instant. 20 consecutive races per version
(`tests/day02/test_seats.py::test_fifty_buyers_ten_seats`), all 20 green.

| Version | Isolation | Attempts that hit a serialization failure (`40001`) | Per race (mean / max) |
| --- | --- | --- | --- |
| `buy_naive` | `READ COMMITTED` | 0, and it oversells instead | n/a |
| `buy_atomic` | `READ COMMITTED` | 0 | 0 / 0 |
| `buy_locked` | `READ COMMITTED` | 0 | 0 / 0 |
| `buy_serializable` | `SERIALIZABLE` | 3,635 over 20 races | 182 / 215 |

- `buy_atomic` and `buy_locked` never fail: a buyer who collides *waits* on the row lock, then
  carries on (atomic re-checks `sold < capacity`, locked reads `sold` after the lock is free).
- `buy_serializable` makes nearly every buyer fail its first attempt: all 50 read `sold = 0`,
  only one write can win, the rest get `40001` and retry from the top.
- No buyer got past retry 3 of the 7 allowed (a second set of 20 races, with live logging on:
  971 reached retry 1, 828 retry 2, 190 retry 3, none further; about 100 retries per race).
  The count swings with timing, so it is a measure of contention, not a constant.

## A2.2 · The same seat twice

20 buyers ask for seat 7 of one show at the same instant
(`tests/day02/test_seats.py::test_twenty_buyers_one_seat`). For `buy_atomic`, `buy_locked` and
`buy_serializable`: 1 ticket, 19 `SeatTaken`, `sold` = 1. 20 consecutive runs, all green.

Which line guarantees `sold` is 1, not 20:

- Every loser has already run `UPDATE shows SET sold = sold + 1` before its ticket `INSERT`.
- `UNIQUE (show_id, seat_no)` lets only one `INSERT` of seat 7 succeed; it picks the winner.
- `raise SeatTaken(...) from exc` in `_insert_ticket` carries the failure out of the buyer's
  `with conn.transaction():` block. An exception leaving that block rolls the whole transaction
  back, so the loser's `sold + 1` is undone with its failed `INSERT`.

Checked by breaking it: a buyer that commits the increment in its own transaction, then inserts
the ticket in a second one, still gave 1 ticket and 19 `SeatTaken`, but left `sold` = 20.
The constraint alone protects the tickets; only the single transaction protects the counter.

## A2.3 · Write skew

10 ushers of one show all go off duty at the same instant
(`tests/day02/test_ushers.py`). 20 consecutive runs of every test, all green.

| Version | Isolation | Outcome | Serialization failures per race (mean / max) |
| --- | --- | --- | --- |
| `go_off_duty_repeatable_read` | `REPEATABLE READ` | all 10 leave, 0 on duty | n/a |
| `go_off_duty_serializable` | `SERIALIZABLE` | 9 leave, 1 refused, 1 on duty | 20 / 27 (402 over 20 races) |
| `go_off_duty_locked` | `READ COMMITTED` + show row `FOR UPDATE` | 9 leave, 1 refused, 1 on duty | 0 / 0 |

- The defect reproduced in 50 of 50 extra runs of the demonstration test. Each usher counts 10
  on duty in its own snapshot and writes only its own row: no two transactions touch the same
  row, so `REPEATABLE READ` has nothing to refuse.
- Reading 2.8: if a decision depends on rows you read but do not write, a lock on the rows you
  write does not protect it. The show row is a row every usher of that show must lock, so it
  becomes the queue.
- The locked fix depends on `READ COMMITTED`: each statement takes a fresh snapshot, so the
  count after the lock sees every usher who left while we waited. At `REPEATABLE READ` the
  snapshot would be older than the wait and the count stale, so the code sets the level itself.
- `SERIALIZABLE` retries much harder here than in A2.1 for its size: every usher's count reads
  the rows every other usher writes. Over another 20 races with live logging, 177 attempts
  reached retry 1, 136 retry 2, 85 retry 3, 38 retry 4, 3 retry 5, none further (8 attempts
  allowed). Fewer workers, but closer to the limit than the seat buyers ever got.

## A2.4 · No double-booked room

`book_room(conn, room, start, end, who)` inserts into `bookings` and lets the exclusion
constraint `no_double_booking` decide (reading 2.9). Its `23P01` becomes `RoomTaken`. Tests in
`tests/day02/test_bookings.py`:

- 20 requests at the same instant for slots 10:00-11:00, 10:01-11:01, ... 10:19-11:19 (every
  pair overlaps): 1 booking, 19 `RoomTaken`.
- 10:00-11:00 and 11:00-12:00 requested at the same instant: both succeed. The range is `[)`,
  so a booking that starts when another ends does not overlap it.
- Against an existing 10:00-11:00: identical, starts inside, ends inside, within, surrounds,
  and the same hour written in Asia/Kolkata time (15:30-16:30 IST) are all refused.
- End equal to start, end before start, or a time with no timezone: refused with `InvalidSlot`
  before the database is asked. The test passes a connection that is already closed, so any
  query would have raised `OperationalError` instead.

### What the race test found

The first version only inserted, and its first run failed with a deadlock (`40P01`). The second
also retried on deadlock (reading 2.10), nothing more. 1 run in 20 failed:

- In 19 runs there were no deadlocks at all.
- In the failing run the race took 146 s. All 20 bookers deadlocked on every attempt, used all
  7 retries, and an 8th attempt deadlocked too. Error context: `while checking exclusion
  constraint on tuple ... in relation "bookings"`.
- No double booking happened. The constraint held; what failed was getting anything done.

Why: an insert adds its index entry *before* checking the constraint. Two overlapping inserts
in flight each find the other's uncommitted entry and wait for it: a deadlock. PostgreSQL takes
`deadlock_timeout` (1 s) to notice, but the retry pause is random, up to 10 ms the first time
and doubling after that, so the retries come straight back into the crowd and deadlock again.

Fix: bookings of one room now queue on a per-room lock taken at the start of the transaction
(`pg_advisory_xact_lock`, since there is no rooms table whose row could be locked as the show
row is in A2.3). The first booker inserts and commits; the next finds a committed booking and
gets `23P01` at once, with no waiting on anyone's uncommitted row. Deadlocks are still retried
(reading 2.7), in case another writer does not use the queue.

After the fix: 20 runs of all day 2 tests and 100 runs of the booking race alone, no failures,
no deadlocks, and the race takes 0.12 s to 0.24 s.

## A2.5 · A work queue

`claim_jobs(conn, n)` locks up to `n` pending jobs with `FOR UPDATE SKIP LOCKED`;
`complete_job(conn, job_id)` sets `done_at` with a conditional update. A worker does both in one
transaction. The claim is the row lock itself, not a column, so it ends with the transaction:
committed, the jobs are done; rolled back, they are pending again. Tests in
`tests/day02/test_jobs.py`:

- 8 workers, 200 jobs, batches of 5, released at the same instant: every job completed exactly
  once (the committed completions, sorted, equal the 200 ids), none left pending.
- The same with 4 of the 8 workers raising once, after claiming a batch and completing its
  first job: still exactly once. The rollback undid the completed job as well as the claim.
- A worker raises after claiming 3 jobs and completing 1; another worker, on another
  connection, then claims the same 3 jobs, all pending. A's connection stays open, so it is the
  rollback that let go, not a disconnect.
- Lab 2 part 7 as a test: while A holds jobs 1 and 2, B's claim returns 3 and 4.

"No worker ever waits": every worker connection has `lock_timeout = 1ms`, so a wait for a lock
fails the test with `55P03` instead of slowing it down. 20 consecutive runs of all day 2 tests:
all green. Jobs per worker were 25 each in most runs and 20 to 30 in the rest.

Checked that the tests catch the two ways a queue goes wrong:

| Broken version | Result |
| --- | --- |
| `FOR UPDATE` without `SKIP LOCKED` | 3 tests fail with `55P03`: workers wait for each other |
| No row lock, unconditional complete | Both race tests fail with `55P03`: two workers take the same job and the second one's `UPDATE` waits for the first |
| The same, with the lock timeout switched off | Both race tests fail: 770 and 790 completions for 200 jobs |

Two rules `claim_jobs` enforces:

- **It must run inside an open transaction.** Outside one, the lock would end with the
  statement, and the next worker could take the same jobs.
- **It must run at READ COMMITTED.** Tried by hand: when another worker has finished a job
  after this transaction's snapshot, READ COMMITTED re-checks `done_at IS NULL` against the
  latest version and skips the job. REPEATABLE READ fails with `40001` instead.

The limit: the *record* of completion is exactly-once, the *work* is not. A worker that does a
job, then fails before committing, has done the work, and the job will be done again by
someone else. Anything the work changes outside this transaction must be safe to repeat (day 3).

## A2.6 · A deadlock, then none

`move_seats(conn, from_show, to_show, n)` takes `n` from one show's `sold` and adds it to the
other's, in one transaction. Each `UPDATE` locks its row until commit.

- `move_seats_naive` updates the source first. A move 1 to 2 and a move 2 to 1 at the same
  moment each lock their source, then wait for each other's: a deadlock.
- `move_seats` updates the lower `show_id` first, whichever way the seats go (reading 2.7:
  lock in a fixed order). It still retries `40P01` through `run_with_retry`, in case some other
  code locks shows in another order.

Tests in `tests/day02/test_moves.py`. Two movers, one each way, one seat per move, both released
together every round:

| Version | Result |
| --- | --- |
| Naive (kept as a demonstration) | Deadlock in round 1, every time (10 of 10 trials by hand, then 20 of 20 test runs), about 1.03 s after the start: `deadlock_timeout` is 1 s. PostgreSQL aborted one move; the other committed. Seats summed to 100 throughout |
| Ordered | 100 rounds, 200 moves, no retries, both shows back at 50 sold. 20 consecutive runs: all green, 0.48 s to 0.96 s each |

Checked from the database's side too: `pg_stat_database.deadlocks` rose by exactly 20 over
those 20 runs, one per naive demonstration, so the 2,000 ordered rounds had none.

### Why the test reads the retry log

`move_seats` retries a deadlock, so a deadlock never reaches the caller as an error, only as a
one-second stall and a log line. With the ordering removed (`for show_id in change:` instead of
`sorted(change)`), the test ran for 100.7 s, logged 98 retries with SQLSTATE `40P01`, and failed
only because it asserts the retry log is empty. Prevention is the ordering; the retry is the
safety net, and the net must not hide the absence of the prevention.

Other tests: a move changes both shows (both ways); a move larger than `sold`, or than the
target's room, raises `CannotMove` (from the `sold_within_capacity` constraint) and changes
nothing; a move to an unknown show raises `LookupError` and changes nothing, even though the
first `UPDATE` had already run; moving to the same show, or 0 seats, is a `ValueError`.

## A2.7 · Read the locks

Lab 2 part 3, with a third session to look. The holder (pid 160895) ran
`SELECT * FROM shows WHERE show_id = 1 FOR UPDATE` in a transaction and stopped there. The
waiter (pid 160896) ran the same statement on its own, and hung. The observer ran `read_locks`
(`src/training/day02/locks.py`): `pg_locks` joined to `pg_stat_activity` on `pid`, for those two
pids. Real output:

| # | Session | Lock type | What | Owner | Mode | Granted | Blocked by | Session's wait |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | holder | relation | shows | | RowShareLock | yes | | Client:ClientRead |
| 2 | holder | relation | shows_pkey | | RowShareLock | yes | | Client:ClientRead |
| 3 | holder | transactionid | 129724 | 160895 | ExclusiveLock | yes | | Client:ClientRead |
| 4 | holder | virtualxid | 3/96188 | | ExclusiveLock | yes | | Client:ClientRead |
| 5 | waiter | relation | shows | | RowShareLock | yes | 160895 | Lock:transactionid |
| 6 | waiter | relation | shows_pkey | | RowShareLock | yes | 160895 | Lock:transactionid |
| 7 | waiter | tuple | shows (0,1) | | AccessExclusiveLock | yes | 160895 | Lock:transactionid |
| 8 | waiter | virtualxid | 4/8558 | | ExclusiveLock | yes | 160895 | Lock:transactionid |
| 9 | waiter | transactionid | 129724 | 160895 | ShareLock | **no** | 160895 | Lock:transactionid |

"Owner" is the session whose transaction a transaction id is: the observer looks it up in
`pg_stat_activity.backend_xid`. "Blocked by" is `pg_blocking_pids`, and "Session's wait" is
`wait_event_type:wait_event`; both describe the whole session, so they repeat on its rows.

The holder:

1. **`shows`, RowShareLock.** The table-level lock every `SELECT ... FOR UPDATE` takes. It only
   conflicts with the modes taken by things like `ALTER TABLE` or `DROP TABLE`, so it keeps the
   table from changing shape underneath the query. It blocks no reader and no other row lock.
2. **`shows_pkey`, RowShareLock.** The same for the table's only index, which the query opened
   to find show 1.
3. **Its own transaction id, ExclusiveLock.** Every transaction that is given an id holds this
   on it until it ends. The holder was given one because locking a row writes the locker's id
   into the row. This is the lock the waiter needs (row 9).
4. **Its own virtual transaction id, ExclusiveLock.** Every transaction has one from its first
   statement. Not part of this wait.

The holder's wait, `Client:ClientRead`, means it is idle in its transaction, waiting for its
client to send something. It holds the row while doing nothing: reading 2.10's "keep
transactions short", and what `idle_in_transaction_session_timeout` is for.

The waiter:

5. and 6. **The same table and index locks as the holder's, granted.** RowShareLock does not
   conflict with RowShareLock, so the wait is not at table level.
7. **A lock on the row's position, page 0 item 1, granted.** The waiter holds it as first in
   line for that row. The mode is how the strength of `FOR UPDATE` is recorded here, not a lock
   on the table. Checked with a third session asking for the same row: it waited on
   `Lock:tuple`, blocked by the waiter, not the holder. So waiters queue in order.
8. **Its own virtual transaction id.** There is no transaction id of its own: it has not locked
   or written anything yet, so it has not been given one.
9. **The wait.** The waiter found the holder's transaction id written in the row, and asks for a
   ShareLock on it. That conflicts with the holder's ExclusiveLock on its own id (row 3), so it is
   granted only when the holder's transaction ends. It is the only row not granted, and
   `pg_blocking_pids` and `Lock:transactionid` say the same.

The point: **a row lock is not a row of `pg_locks`.** Nothing in the table says "the holder
locks show 1". The lock is written in the row itself. A waiter shows up as waiting for the
holder's *transaction* to end, and you get from there to the row only through the waiter's
tuple lock (row 7) or its query.

Then the holder rolled back, and the waiter returned its row. Lab part 3's own query
(`pg_stat_activity WHERE wait_event_type = 'Lock'`) gave one row: the waiter, `active`, with its
query.

`tests/day02/test_locks.py` pins all nine rows, with ids replaced by whose they are, so a change
to any of them fails the test. 50 consecutive runs: all green.
