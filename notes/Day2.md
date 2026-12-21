# Day 2 · Transactions, isolation and locks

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
