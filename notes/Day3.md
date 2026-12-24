# Day 3 · Failure, retries and idempotency

A timeout doesn't mean "it failed", it means "I don't know". So give every request a key that makes it safe to repeat, and never record "paid" or "not paid" without evidence.

You can't guarantee a message arrives exactly once, but you can make sure it only takes effect once. Let a database constraint decide who was first, and save the result in the same transaction as the work.

Day 3 is about one request whose fate you don't know. Day 2's bugs came from two requests at once. Here, a timeout means unknown, not failed, because a lost request and a lost reply look the same to the caller. You build a bookshop order API that charges through PayStub, a fake payment provider whose faults you switch on.

Main ideas
Unknown outcomes: ask the provider, repeat safely, or record "unknown" and settle it later.
Idempotency keys: the client sends the same key with every retry of one order. A primary key on (client_id, key) makes sure the order is placed once.
Retries: use backoff, jitter and a deadline, only for temporary failures, and in only one layer.
No open transaction during an HTTP call: commit the order as pending, call the provider, then record the result in a second transaction.
Outbox: save the event in the same transaction as the order, and publish it afterwards.

1 - Charge.	saw 201, ch_1. Customer charged.
2 - Same request again.	saw 201, ch_1.	No second charge.
3 - fail_before.	saw 503. Customer not charged.
4 - fail_after. saw	504.	Customer charged
5 - slow.	curl exits with code 28.	customer charged.
6 - In steps 3, 4 and 5 the caller got no success. The customer was not charged in step 3 (fail_before), but was charged in step 4 (fail_after) and step 5 (slow). The error didn't tell me which: step 3 gave a 503, step 4 a 504, and step 5 gave no reply at all, only curl giving up after 2 seconds. The only thing that told me was asking the provider with GET /charges/{key}: 404 for order-2, and 200 with a charge for order-3 and order-4.

PSQL
DO NOTHING still waits. B hangs because it can't know if the key is taken until A finishes.
B can't see the row it's waiting for. A SELECT from B shows 0 rows.
A's ending decides B's answer. If A commits, B gets INSERT 0 0, meaning someone else did it. If A rolls back, B gets INSERT 0 1, and the job is now B's.
Losing isn't an error. As in day 2 part 2, your code has to check the row count.


## A3.1 · The retry helper

`call_with_retries` in `src/training/day03/retries.py`, built from `briefs/call_with_retries.md`.
Tests in `tests/day03/test_retries.py`: 14 tests, 32 cases, about 1 s, with no real clock or
sleep.

| Acceptance | Test that shows it |
| --- | --- |
| Never sleeps past the deadline | `test_never_sleeps_past_the_deadline` |
| Never retries a rejected error | `test_never_retries_a_rejected_error` |
| Never more than `max_attempts` calls | `test_never_makes_more_than_max_attempts_calls` |
| Every delay within its bound | `test_every_wait_is_within_the_bound_for_its_attempt` |

How it was built: the brief first, then the tests by a separate agent that was given only the
brief, then the code. Checksums of the test files were the same before and after the code was
written. The implementer never needed a test changed.

Do the tests catch mistakes? 15 broken versions of the code were run against them, and all 15
failed. Four were caught by one test only:

| Broken version | The only test that noticed |
| --- | --- |
| Accepts a NaN deadline, which switches the deadline off | `test_rejects_invalid_settings_before_calling` |
| Works out the bound with `2.0 ** n`, which overflows at n = 1024 | `test_two_thousand_attempts_do_not_overflow` |
| Catches `BaseException`, so Ctrl+C is retried | `test_keyboard_interrupt_is_not_retried` |
| Skips `sleep` when the wait is 0 | `test_never_sleeps_past_the_deadline` |

A helper that never waits stays within every upper bound, so the bound alone does not prove there
is any backoff. `test_waits_are_the_draws_of_the_given_rng` checks the exact waits.

Limits:

- The deadline covers planned waits. It does not interrupt a call that is still running, and a
  real `sleep` can run slightly over.
- `Retry-After` is not supported.

## A3.2 · An order endpoint that is safe to repeat

`create_app` in `src/training/day03/orders.py`, with the key logic in `idempotency.py` and the
tables in `schema.py`, built from `briefs/post_orders.md`. Tests in `tests/day03/test_orders.py`:
16 tests, 61 cases, about 8 s.

| Acceptance | Test that shows it |
| --- | --- |
| A missing header is 400 | `test_a_missing_key_is_400` |
| Fifty identical requests, one order, one answer | `test_fifty_identical_requests_at_once_place_one_order` |
| Same key, different body is 422 | `test_the_same_key_with_a_different_order_is_422` |
| A replay returns the stored body | `test_a_replay_returns_the_stored_body_not_a_new_one` |
| The client id is never taken from the body | `test_a_client_id_in_the_body_is_refused` |

Why fifty requests give one order: the primary key on `(client_id, key)`. The first `INSERT` wins.
The others wait inside `INSERT ... ON CONFLICT DO NOTHING` until it commits, then insert nothing
and read its stored answer. The key, the order and the answer are one transaction, so a failure
leaves none of them.

What came up on the way:

- **`jsonb` does not keep the order of fields.** The first answer would have been
  `{"order_id", "status"}` and every replay `{"status", "order_id"}`. The first answer is now read
  back from the stored one (`UPDATE ... RETURNING`), so all of them are the same bytes.
- **FastAPI's default 422 can turn into a 500.** It repeats the invalid input, and cannot write
  `NaN` or an unpaired surrogate as JSON. The agent writing the tests found this. The brief was
  amended and the same agent added one test. The endpoint's own 422 leaves the input out.

Attacks beyond the tests, with two real server processes on one database:

| Attack | Result |
| --- | --- |
| 50 identical requests split over both servers, 5 times | One order and one body each time |
| Server killed (SIGKILL) after claiming the key, before inserting the order; same request sent to the other server | The client saw a dropped connection. The retry waited for the dead attempt to be rolled back, then got 201. One order |

14 broken versions of the code were run against the tests, and all 14 failed. Three of them are
about overlapping requests: check-then-insert, answering 409 during an overlap, and REPEATABLE
READ. Those were run against the two overlap tests alone, and both tests caught all three.

Limits:

- If the database is down, the client gets a plain 500.
- Keys are never deleted (A3.7).

## A3.3 · Paying for the order

`create_app` in `src/training/day03/checkout.py`, with the PayStub calls in `payments.py`, built
from `briefs/pay_for_the_order.md`. Tests in `tests/day03/test_checkout.py`: 22 tests, 68 cases,
about 20 s. A3.2's endpoint is kept in `orders.py`; the parts both use are in `api.py`.

The three steps: (1) commit the key and a `payment_pending` order; (2) call PayStub with no
database connection open; (3) commit the outcome, the answer and, if needed, a reconciliation row.

| PayStub | Order | Charges | Answer |
| --- | --- | --- | --- |
| `ok` | `paid` | 1 | 201 |
| `fail_before` | `payment_failed` | 0 | 402 |
| `fail_after` | `paid` | 1 | 201 |
| `slow` | `paid` | 1 | 201 |
| stopped | `payment_unknown`, with a reconciliation row | not known | 202 |

**When is it "not paid"?** Only when PayStub answered every attempt and has no charge under the
key. After a timeout, a 502 or a 504, "404, no charge" is not proof: the charge may still be on its
way. One doubtful attempt makes the whole order `payment_unknown`.

**Who retries?** Only the payment step: at most 3 attempts, no wait planned to end after 5 s, the
same key each time. The database code and httpx do not retry.

**How do I know no transaction is open during a call?** `checkout.py` closes its connection before
calling PayStub and opens another afterwards. The test looks in `pg_stat_activity` from inside
PayStub, during every POST and GET, and finds no connection of the app's.

What came up on the way:

- **PayStub's key must include the client.** Keys are unique per client. With the bare key, a
  second client's order would be marked paid with the first client's charge.
- **Some keys break the lookup.** A key containing `/` or `%` asks for a different URL unless it is
  encoded again. PayStub answers 404, and an order that was charged looks unpaid.
- **The 5-second limit had no test at first.** The agent writing the tests reported it. `clock`
  became a parameter, and the same agent added the test.

Attacks with real processes:

| Attack | Result |
| --- | --- |
| Shop killed (SIGKILL) mid-payment, restarted, same request sent | 409. The order is still `payment_pending`, and PayStub has the charge. A3.4 has to settle it |
| PayStub killed mid-payment | 202, `payment_unknown` |
| PayStub stopped | 202 after 0.2 s |
| PayStub accepts the connection and never replies | 202 after 8.2 s, the longest a customer waits with 2 s timeouts |

14 broken versions of the code were run against the tests, and all 14 failed.

Limits:

- An order whose shop died mid-payment stays `payment_pending`, with no reconciliation row. A3.4
  has to look for those as well as for `payment_unknown`.
- A repeat of an unknown order keeps getting 202 until A3.4 settles it.

## A3.4 · The reconciler

`reconcile` in `src/training/day03/reconciler.py`, built from `briefs/reconciler.md`. Tests in
`tests/day03/test_reconciler.py`: 21 tests, 54 cases. One run by hand:
`uv run python -m training.day03.reconciler`.

One run: take over orders a dead shop left `payment_pending`, claim unsettled ones, ask PayStub
about each once, and record what it said.

| PayStub answers | The order | Answer under the key |
| --- | --- | --- |
| 200 with the right charge | `paid` | 201 |
| 404, more than 60 s after the order became unknown | `payment_failed` | 402 |
| 404 sooner, an error, or nothing | stays `payment_unknown` | stays 202 |

| Acceptance | Test that shows it |
| --- | --- |
| Running it twice changes nothing the second time | `test_a_second_run_changes_nothing` |
| Two copies never process the same order | `test_two_runs_at_once_never_process_the_same_order` |
| PayStub still down: the order stays unknown | `test_paystub_down_leaves_the_order_unknown` |
| The evidence is recorded | `test_the_evidence_is_recorded_on_every_check` |

**Why not `SKIP LOCKED` alone?** Its lock ends with the transaction, and no transaction may stay
open during a call to PayStub. So a run uses `SKIP LOCKED` for a moment, to write its claim id and
an end time into the row, and commits. The claim holds after the lock is gone. If the run dies, the
claim lapses (300 s) and another run takes the order.

What came up on the way (the agent writing the tests found all three by reading the brief):

- **One lease for a whole batch is not enough.** A run with many slow answers could lose its later
  orders and still ask about them. The claim is now renewed just before each request.
- **An order that can never be recorded would always come first.** The time of the check is now
  saved before asking, and one failure does not stop the run.
- **A charge can arrive after the order was settled as not paid,** if a shop stalls for minutes
  before charging. The shop now logs an error with the charge id, because a refund is due.

Attacks with real processes:

| Attack | Result |
| --- | --- |
| Shop killed mid-payment | 409 until the reconciler takes the order over, then 201: paid |
| Shop frozen mid-payment, reconciler runs, shop thawed | Paid once, and the client gets 201 |
| PayStub stopped, then started again | Unknown, still unknown (404 too early), then not paid |
| Three reconcilers at once, 30 unknown orders | All 30 paid, each asked about exactly once |
| Reconciler killed after 5 of 20 orders | The next run leaves the claims alone; once they lapse, the other 15 are settled |

15 broken versions of the code were run against the tests, and all 15 failed.

Limits:

- "Not paid" assumes PayStub never takes longer than 60 s to act on a request.
- If a charge arrives after that and the shop is dead, nothing logs it.
- PayStub forgets its charges when it restarts, so after a restart a 404 can be wrong. A real
  provider keeps them.
- Nothing runs the reconciler on a schedule.

## A3.5 · Editing without overwriting

`GET` and `PATCH /orders/{id}` in `src/training/day03/edits.py`, built from
`briefs/edit_the_order.md`. Tests in `tests/day03/test_edits.py`: 18 tests, 44 cases. `GET` is not
in the exercise, but without it a client cannot learn the version it has to send.

| Acceptance | Test that shows it |
| --- | --- |
| A stale version is 412 | `test_a_stale_version_is_412_and_changes_nothing` |
| A missing header is 428 | `test_a_missing_if_match_is_428_and_changes_nothing` |
| Two patches at once: one success, one 412 | `test_patches_at_once_from_one_version_give_one_success` |
| The version goes up by exactly one | `test_the_version_goes_up_by_one_per_change` |

**The line that does it:** `UPDATE orders SET address = ..., version = version + 1 WHERE order_id = ...
AND version = ...`. The check and the write are one statement. Of two at once, the second waits for
the first's row lock, looks at the row again, finds another version and updates nothing.

Choices:

- **A payment moves the version too.** `GET` shows the status, so two different copies of an order
  must not share an `ETag`. An edit saved after the payment settles gets 412.
- **The 412 does not give the new version.** A client could resend with it without looking.
- **Another client's order gives the same 404 as no order,** byte for byte.
- **`If-Match: *` is refused.** It means "any version" and would switch the check off.

What came up on the way: **when PostgreSQL refuses a row, its error can quote the whole row.** The
reconciler logged such errors in full, so an address could have ended up in the log. It now logs the
kind of error and its first line. The agent writing the tests pointed this out.

Attacks with two real servers on one database:

| Attack | Result |
| --- | --- |
| 200 pairs of edits at the same moment, one to each server | Every pair gave one 200 and one 412. The version went up by 200 |
| Address changed while the payment was running | Kept. The version went up once for the edit and once for the payment |

13 broken versions of the code were run against the tests, and all 13 failed.

Limits:

- After a lost reply, a client that finds somebody else's address cannot tell whether its own change
  was refused or overwritten later.
- PostgreSQL's own server log, and the web server's log of an unexpected 500, can still quote a row.
- Order ids come from one sequence, so the gaps show how many orders other clients place.

## A3.6 · An outbox

Built from `briefs/outbox.md`. The event is saved with the order (`outbox.py`), a relay publishes it
to a broker played by a table (`broker.py`), and the warehouse reserves stock (`warehouse.py`). Tests
in `tests/day03/test_outbox.py`: 20 tests, 35 cases. One run of each by hand:
`uv run python -m training.day03.outbox`, then `uv run python -m training.day03.warehouse`.

**Acceptance:** `test_a_crash_between_publishing_and_marking_reserves_stock_once`. A real relay
process dies after the broker has the message and before the event is marked sent. The next relay
publishes it again: two messages, one reservation.

| If this dies | What is left | Why nothing is lost or doubled |
| --- | --- | --- |
| The shop, while saving the order | Neither order nor event | One transaction |
| The relay, before publishing | An unsent event | The next run publishes it |
| The relay, after publishing | A published event, still unsent in the outbox | It is published again, and the inbox stops the repeat |
| The consumer, before its commit | An unacknowledged message, nothing reserved | It is delivered again |
| The consumer, after its commit | An unacknowledged message, stock reserved | It is delivered again, and the inbox stops the repeat |

So delivery is at least once, and the effect is exactly once.

Choices:

- **The event is written when the order is paid,** by the shop or the reconciler, not when it is
  first saved. The warehouse should not hold books for an order that is never paid.
- **Not enough stock is recorded as `short`.** The customer has paid, so a person has to deal with
  it: `SELECT * FROM stock_reservations WHERE status = 'short'`.
- **The relay holds a transaction open while it publishes,** unlike A3.3 and A3.4. Its lock is on
  one row that every other relay skips, and it goes away if the relay dies.

What came up on the way (found by the agent writing the tests, from the brief alone):

- **A relay that hangs, or whose machine disappears, could keep its lock for hours.** Its connection
  now has `idle_in_transaction_session_timeout` at 30 s: PostgreSQL ends the session itself.
- **Only the code prevented a second event for one order.** A unique index does now.

Chaos run: 40 paid orders, 25 copies in stock, and relays and consumers that died at random moments
(18 relays and 19 consumers did). 48 messages were published for the 40 events, one of them 4
times. Result: 25 reserved, 15 short, every order dealt with once.

15 broken versions of the code were run against the tests, and all 15 failed.

Limits:

- An event the broker always refuses stops every run of the relay, with an error.
- A message that always fails stays in the queue. 100 of them would hide everything behind them. A
  real system moves them to a dead-letter queue.
- Events can be published in a different order from the one the orders were paid in.
- Nothing runs the relay or the consumer on a schedule, and old rows are never deleted.

## A3.7 · The life of a key

`expire_keys` in `src/training/day03/expiry.py`. Tests in `tests/day03/test_expiry.py`: 15 tests, 29
cases. One run by hand: `uv run python -m training.day03.expiry --older-than-days 30`.

**Acceptance:** `test_a_request_repeated_after_its_key_expires_is_treated_as_new`. After the key is
deleted, the same request places a second order.

### The minimum safe age

A key must live at least as long as its request can still arrive again, counted from the first
time it arrived:

> the client's whole retry window (its deadline, or attempts x timeout plus the waits)
> + the longest time a request can be kept and sent later (an app that was offline, a queue, a form
> left open in a tab)
> + a margin for delays on the way and clocks that disagree

Example: a client retries for 24 hours, and its app keeps unsent orders for 7 days. The minimum is 8
days, so I would set 14. If a client never stops retrying, no age is safe.

### Why this is dangerous for payments

Deleting a key makes the server forget that it already did the work. For a payment that means money.
Tried by hand, on a paid order whose key was deleted:

| What else protects the order | The same request again |
| --- | --- |
| The unique `payment_key` on `orders` | 500, no second order |
| Nothing (constraint removed) | 201: a second paid order on the first charge. Two books, one payment |
| Nothing, and the provider has forgotten the key too | By reasoning, not tried: a second charge |

The provider forgets keys after an age of its own, so its memory is no protection either. The job
therefore never deletes the key of a payment, whatever its age or outcome. For this shop, where
every order is paid for, it deletes nothing. That is the right answer for money: keep the key as
long as the record.

What came up on the way:

- **My first rule let a payment's key go once its order was deleted.** The agent writing the tests
  tried it: the same request then gave a second paid order on the first charge, because the unique
  `payment_key` had gone with the order. Such keys are now kept too.
- **A repeat could get a 500** if its key was deleted between the claim and the read of the answer.
  `claim_key` now claims again.

Attacks:

| Attack | Result |
| --- | --- |
| 20 clients repeating one request for 6 s while 3 jobs delete its key as soon as they can | 580 replies, all 201. 70 deletions, 71 orders, every one of them answered |
| 200,000 payment keys and 5,000 others, in batches of 100 | The 5,000 deleted in 0.9 s, the payment keys untouched |

11 broken versions of the code were run against the tests, and all 11 failed.

Limits:

- Nothing runs the job on a schedule, and the keys of payments pile up with the orders.
- The inbox of A3.6 has the same question: a row deleted too early lets an old event reserve stock
  again.
