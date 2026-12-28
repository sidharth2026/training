# Day 4 Holds, leases and unknown outcomes
You sell the last few concert tickets without selling one twice. Paying takes seconds, and day 2 says you can't keep a transaction open that long. So you set the ticket aside first (a hold), take the payment, then confirm or release it.

Main ideas
Four states: held, confirmed, released and in_doubt. Everything except released counts as taken.
A hold has a time limit (a lease), measured on the database's clock.
The release rule: only free a ticket when you have evidence that nobody paid. An empty seat can be fixed tomorrow, but a seat sold twice can't.
Write down "payment started" before calling PayStub. When time runs out, that record tells you whether the ticket is safe to free.
"No such charge" isn't proof straight away, as in A3.4.

## A4.1 · The hold service

`reserve`, `start_payment`, `confirm` and `release` in `src/training/day04/holds.py`, tables in
`src/training/day04/schema.py`. Tests in `tests/day04/test_holds.py`: 48 tests, 120 cases, written
from the brief by a separate agent.

### Where each change of state happens

| Change | The one conditional `UPDATE` | Its condition |
| --- | --- | --- |
| Payment started (stays `held`) | `START_PAYMENT` | held, no payment yet, lease not ended |
| `held` or `in_doubt` to `confirmed` | `CONFIRM` | held or in_doubt |
| `held` to `released` | `RELEASE` | held, and no payment started or evidence given |

If the `UPDATE` changes no row, a `SELECT` then finds out why, only to choose the right answer:
"already done" or "refused".

### What the handbook's code does in four cases

| Case | Result |
| --- | --- |
| 20 buyers, 5 tickets, connection set to REPEATABLE READ | 20 holds |
| The same request id for another event | The first event's hold comes back |
| `start_payment` on a connection with a transaction open | Not saved, lost if the process dies |
| Two workers start a payment for the same hold | Both are allowed |

The first one is day 2's lesson again: the lock makes the buyers queue, but each one counts in a
snapshot taken before it queued.

### Only one payment attempt per hold

Two workers handle one request, and both start paying. The first is told "not charged" and releases
the ticket, and somebody else gets it. Then the second worker's charge goes through: paid, and no
ticket.

So only the first `start_payment` succeeds. If that worker dies, nobody takes over: the lease ends,
the hold becomes `in_doubt`, and the reconciler finds out. The first plan did allow a second attempt.
The agent that wrote the tests found the hole in the brief before there was any code.

### Differences from the handbook

- A column `evidence` on `holds`, and a constraint: once a payment was started, a hold cannot be
  released without saying how it is known that nothing was charged.
- `clock_timestamp()` instead of `now()`. `now()` is the time the transaction began, so a worker that
  froze would record a payment start that is too early.
- A second `start_payment` is refused. The handbook's allows it.

### Tried

- 18 broken versions of the code: the tests caught all of them.
- 1,019 holds with duplicate workers, workers that die after charging, leases of 5 to 400 ms and two
  sweepers: never over capacity, and nobody was charged and then lost the ticket. The same run with a
  second payment attempt allowed: 31 buyers were charged and lost theirs.
- 20 processes killed with SIGKILL right after `start_payment`: all 20 starts were on record.
- The 120 cases passed 9 runs in a row, three at a time.

### Known limits

- A worker can freeze after `start_payment` and charge much later than the recorded time. A4.4 has to
  allow for that when it decides that "no such charge" is proof.
- `confirm` on a released hold is refused, but nothing is stored about it. A4.2 has to deal with that
  refund.

## A4.2 · Buying a ticket

`POST /events/{id}/purchases` in `src/training/day04/api.py`, the steps in
`src/training/day04/purchases.py`. Tests in `tests/day04/test_purchases.py`: 39 tests, 98 cases,
written from the brief by a separate agent. By hand: start PayStub on port 8100, then
`uv run python -m training.day04.tickets`.

### The steps

1. `reserve` the tickets
2. store the amount
3. `start_payment`
4. charge through PayStub, with no database connection open
5. paid: store the charge id, then `confirm`. Not paid: `release` with evidence. Unknown: leave it
6. answer with the state the hold has now

Each step is committed before the next one begins.

### The fault table

| PayStub | Hold | Charges | Answer |
| --- | --- | --- | --- |
| `ok` | `confirmed` | 1 | 201 |
| `fail_before` | `released` | 0 | 402 |
| `fail_after` | `confirmed` | 1 | 201 |
| `slow` | `confirmed` | 1 | 201 |
| stopped | `held`, payment started | not known | 202 |

### The shop is killed in the middle

Tried with real processes and SIGKILL, then the same request sent again to another server:

| Killed | Hold | Charges | The same request again |
| --- | --- | --- | --- |
| before `start_payment` | `held` | 0 | 201: the repeat finishes the purchase, 1 charge |
| between `start_payment` and the charge | `held` | 0 | 202, until the reconciler has asked |
| between the charge and storing it | `held` | 1 | 202, until the reconciler has asked |
| between storing the charge and `confirm` | `held` | 1 | 201: the repeat confirms it |
| after `confirm` | `confirmed` | 1 | 201 |

The second and third row look the same from our side: a payment was started, and nothing more is
known. Only PayStub can tell them apart. That is why neither may be released.

### What came up on the way

- **A free ticket.** The bookshop uses the same PayStub. A ticket bought with the key of a book order
  at the same price got the charge for the book. The keys of tickets now start with `tickets:`.
- **A repeat could have given a ticket away during the payment**, if the lease ended meanwhile. The
  brief left it open, and the agent writing the tests found it. The repeat now releases without
  evidence, and the database refuses that once a payment was started.
- **There is no table of idempotency keys.** The hold is the record of the request, so the stored
  answer and the state cannot disagree. A repeat during the payment gets 202, not day 3's 409.
- **Refund due** is a charge id in `payments` next to a hold that is `released`. It is also logged:
  `SELECT request_id, charge_id FROM holds JOIN payments USING (hold_id) WHERE state = 'released'
  AND charge_id IS NOT NULL`

### Tried

- 17 broken versions of this code: the tests caught all of them.
- Two servers, duplicate requests, changing faults, leases of a quarter of a second and a sweeper, two
  runs with 588 holds: never over capacity, no confirmed ticket without its own charge, nobody
  charged and then released, and no final answer that changed. The same run with the fault of the
  second point above planted: one buyer was charged and lost the ticket.

### Known limits

- A charge that arrives after the shop gave up or died is only safe if A4.4 waits long enough before
  it takes "no such charge" as proof.
- One process pays for about 40 purchases at a time. If PayStub is slow in a rush, the others wait.

## A4.3 · The sweeper

`sweep` and `run` in `src/training/day04/sweeper.py`. Tests in `tests/day04/test_sweeper.py`: 29 tests,
57 cases, written from the brief by a separate agent. One run by hand:
`uv run python -m training.day04.sweeper`. Every two seconds: put `watch -n 2` in front.

### What it does with a hold whose lease has ended

| Our records say | The hold becomes | Tickets |
| --- | --- | --- |
| No payment was started | `released` | free again |
| A payment was started | `in_doubt`, with an open reconciliation | still counted |

The clock says that the time ran out. It does not say what happened. Only `payment_started_at` does.

### One statement

Finding the holds, changing them and opening the reconciliations is one SQL statement, committed as
soon as it has run.

- The handbook's version uses a transaction with several statements. Tried by hand: a sweeper that
  froze just before its `COMMIT` kept its rows locked, and a buyer who had paid could not be confirmed.
- With one statement there is no such moment. A frozen sweeper blocks nobody.
- `FOR UPDATE SKIP LOCKED` lets several sweepers run at once. Nobody waits, and each hold is settled
  once.

### `now()` here, `clock_timestamp()` in A4.1

With 60,000 live holds, finding the overdue ones took 0.2 ms with `now()` and 20 ms with
`clock_timestamp()`. `now()` has one value for the whole statement, so PostgreSQL can jump to the right
place in the index `holds_due`. `clock_timestamp()` can change from row to row, so it has to look at
every live hold.

### What came up on the way

- **A sweeper that dies has not always done nothing.** Killed in the middle of its statement, the
  database finished the work anyway. The promise is all or nothing: every hold of the batch is settled
  with its reconciliation, or none is.
- **Locked holds must not count towards the batch.** Otherwise four sweepers get in each other's way,
  see short batches and stop: 1,950 of 2,000 holds were left over.
- **A stricter default isolation level** made three of four sweepers fail. A run now sets READ
  COMMITTED itself.

### Tried

- 13 broken versions of this code: the tests caught all of them.
- Purchases on two servers, holds nobody paid for, and four sweepers that were killed 72 times in 20
  seconds: never over capacity, no hold in doubt without its reconciliation, nobody charged and then
  released, and no hold more than 0.52 seconds overdue. The same run with a sweeper that ignores
  started payments: 57 buyers were charged and lost their ticket.

### Known limits

- Nothing starts the sweeper by itself. If the timer stops, tickets stay reserved: too full, never
  sold twice. The number to watch is how long the oldest hold is overdue.
- A hold that cannot be written stops the run, and every overdue hold behind it stays reserved. Nothing
  in the tables can cause that today.

## A4.4 · The reconciler

`reconcile` and `open_longer_than` in `src/training/day04/reconciler.py`. Tests in
`tests/day04/test_reconciler.py`: 40 tests, 111 cases, written from the brief by a separate agent. By
hand:

- one run: `uv run python -m training.day04.reconciler`
- the old ones: `uv run python -m training.day04.reconciler --open-longer-than 3600`

### What counts as evidence

| What it finds | The hold |
| --- | --- |
| A charge id already on record | `confirmed`, without asking PayStub |
| PayStub has the charge, for the right amount | `confirmed` |
| PayStub's own 404, more than 60 s after the payment started | `released` |
| The same 404, sooner | stays `in_doubt` |
| Any other answer, or none | stays `in_doubt` |

**What does "no such charge" prove, and when?** Only that there is none *now*. A request can still be on
its way. It becomes proof when no attempt can still arrive: a payment can be sending for at most 12
seconds, plus a margin of 48.

### Invariant 5 in one query

Every hold in doubt has an open reconciliation, and every open reconciliation belongs to a hold in
doubt. This must return no rows. It runs after every test of the file:

```sql
SELECT h.request_id, h.state, r.hold_id IS NOT NULL AS has_open_reconciliation
  FROM holds h
  FULL JOIN (SELECT hold_id FROM reconciliations WHERE resolved_at IS NULL) r USING (hold_id)
 WHERE (h.state = 'in_doubt') IS DISTINCT FROM (r.hold_id IS NOT NULL);
```

### The reviewer's list, tried with real processes

| What was done | How it ended |
| --- | --- |
| Shop killed between `start_payment` and the charge | `in_doubt`, then `released`. The buyer gets 402 |
| Shop killed after the charge, before storing it | `in_doubt`, then `confirmed`. The buyer gets 201 |
| Shop killed after storing the charge, PayStub restarted and forgot it | `confirmed` from our own record |
| PayStub stopped for longer than the lease | Nothing changed while it was down. Then `released`: it never got the request |
| Three shops, four sweepers and two reconcilers, killed 76 times during purchases | 102 charges, 102 confirmed tickets, nothing left open |

### No claims, unlike A3.4

There, a run reserved an order before working on it. Here two copies may ask about the same hold, which
is harmless, and only one of them can settle it. Less code, same result.

### What came up on the way

- **A 404 from the wrong server** looks like "no charge". With a mistyped address, day 3's check would
  have released every paid ticket in doubt. Only PayStub's own text counts now.
- **A release could overtake a charge id that had just been stored.** PostgreSQL re-checks a row that a
  statement locks, but not a row that it only reads. The release now locks the row in `payments` too.
- **The first attack could not see a reconciler that does not wait.** It found nothing wrong with either
  version. With faults on every request and shorter leases it did: 16 buyers charged without a ticket.
  An attack that finds nothing is only worth something if it finds a planted bug.
- **A day 3 test failed once** (`test_the_claims_of_a_dead_run_lapse`). It gives a new Python program 4
  seconds to start. That takes 0.8 seconds normally, and took 5.2 while the attacks were running. The
  cause is the time limit in the test, not the code.

### Known limits

- PayStub keeps its charges in memory. If it charges, and stops before the shop learns the charge id,
  the charge is forgotten and the ticket is released. A real provider keeps its records.
- A request that is held up for longer than 60 seconds, in the shop, the network or PayStub, can still
  charge after the release. The shop logs it if it is still waiting. Otherwise nobody does.
- A record that stays open is only listed. A person has to look at it.

## A4.5 · The machine against the database

`HoldServiceMachine` in `tests/day04/test_service_machine.py`. It is lab 4's state machine, but its rules
call the real `reserve`, `start_payment`, `confirm`, `release`, `sweep` and `reconcile`. Time passes by
shifting the leases in the table. Each run tries 200 random sequences of up to 15 steps.

After every step, one SQL statement looks for broken invariants and names them:

| Invariant | What the SQL looks for |
| --- | --- |
| 1 | An event whose holds that are not released add up to more than its capacity |
| 3 | A hold that was `confirmed` or `released` before and is something else now |
| 4 | A `released` hold whose payment was started, without evidence from the provider |
| 5 | A hold in doubt without an open reconciliation, or the other way round |

### Bugs planted in the sweeper, and the shortest sequence that shows each

**It releases on the clock**, whether or not a payment was started. Invariant 4:

```text
requests_0 = state.first_hold(quantity=1, paying=False)
state.start_payment(request_id=requests_0)
state.time_passes(minutes=5, swept=True)
```

A ticket was held, its payment started, the lease ran out, and the ticket was given away. The same three
steps as in the lab. If the planted sweeper leaves out the evidence, the machine is not even needed:
the constraint `released_on_evidence` refuses the write.

**It opens no reconciliation.** Invariant 5: a hold is in doubt and nobody is told.

```text
requests_0 = state.first_hold(quantity=1, paying=True)
state.time_passes(minutes=5, swept=True)
```

**It also sweeps confirmed holds.** Invariant 3: a sale is undone.

```text
requests_0 = state.first_hold(quantity=1, paying=False)
state.confirm(request_id=requests_0)
state.time_passes(minutes=5, swept=True)
```

These three stay in the file as tests marked `demonstration`: they pass as long as the machine finds the
bug.

### How the sequences are chosen matters more than how many there are

The first version spent its steps on sweeping empty tables: 296 sweeps for 20 reservations. What helped:

- Every sequence starts with one hold, sometimes already being paid for.
- 5 seats and orders of 1 to 5, instead of 10 seats and orders of 1 to 6. Two orders now often add up to
  too much, so overselling gets a chance to show.
- Reconciling only when something is in doubt.

How often one full run found a planted bug, in 4 runs each: the sweeper's bugs 4 of 4, most others 3 or 4
of 4, but **"holds in doubt are not counted" only 1 of 4**. A run that passes says "not found this time".
The example tests of A4.1 catch that one every time, so both kinds are needed.

## A4.6 · Fencing

`TicketPrinter` in `src/training/day04/printer.py`: it remembers the highest token it has seen for each
event and prints only for a higher one. The token is the `hold_id`. Tests in
`tests/day04/test_printer.py`: 6 tests.

### The timeline of 4.6, replayed

The lease check is taken out of `start_payment` for this test.

| Time | What happens |
| --- | --- |
| 0:00 | Worker A reserves the last ticket for buyer 1. Token 1 |
| 0:10 | A freezes |
| 5:00 | The lease ends and the sweeper releases the hold |
| 5:01 | Buyer 2 reserves the ticket, pays and gets it printed. Token 2 |
| 6:00 | A wakes, charges buyer 1 and asks to print with token 1. **Refused: 1 is not above 2** |

Also tried with a real process, stopped with SIGSTOP and woken with SIGCONT: the same.

### What the token does and does not protect

- **It protects the ticket, not the money.** Buyer 1 was charged. With the check in `start_payment` in
  place, the same worker stops before any money moves. The check is the first line of defence, and the
  token is for things that cannot look into our table.
- **It works only once the newer token has arrived.** If A wakes before buyer 2's ticket is printed, the
  printer has seen nothing higher, and prints for both.
- **It fits only one seat per event.** With two seats, both buyers are in the right, but the slower one
  has the lower token and is refused after paying. A real hall needs a token for each seat.
- The printer keeps its memory in the process. After a restart it would accept an old token.

The second and third point are tests marked `demonstration`.

The worker in the test prints before it calls `confirm`. The other way round, `confirm` would refuse a
released hold first, and the printer would never be asked.

## A4.7 · Renewal

`renew` in `src/training/day04/holds.py`, and a column `renewals` on `holds`. Tests in
`tests/day04/test_renewal.py`: 11 tests, 18 cases. The state machine of A4.5 has a renew rule now and
still passes.

A renewal gives the hold 5 more minutes *from now*. It never makes a lease shorter. Like every change of
a hold it is one conditional `UPDATE`. Its conditions:

| Condition | Otherwise |
| --- | --- |
| The hold is `held` | refused |
| Its lease has not ended. Exactly at the end is too late | refused |
| It has been renewed fewer than 3 times | `RenewalsUsedUp` |
| No payment was started | `PaymentAlreadyStarted` |

### The bound

> The longest possible life of a hold is its first lease plus three renewals: 5 + 3 x 5 = **20 minutes**
> in the ticket shop. After that the next run of the sweeper settles it.

Why it holds:

- A renewal ends 5 minutes from now, and "now" is before the old end. So each one adds less than 5
  minutes.
- There are at most three. The `UPDATE` checks it, and the constraint `renewed_at_most_three_times` does
  too, against any later code. Ten renewals at the same instant: three succeed.
- The caller cannot choose the length. With a length as an argument, one call could ask for a year, and
  there would be no bound to state.

`test_the_longest_life_of_a_hold_is_its_lease_and_three_renewals` renews three times at the last
possible microsecond.

### Two decisions the exercise leaves open

- **No renewal once a payment was started.** Renewal is for a buyer who is still typing. Later it would
  only keep an unknown payment away from the reconciler for longer.
- **A repeated click uses up a renewal.** Renewing has no key of its own, so two quick clicks count
  twice.

### Tried

9 broken versions of `renew`: the tests caught all of them. The state machine noticed only 2 (a fourth
renewal, and a renewal after the end), which is A4.5's lesson again: it needs the example tests beside
it.
