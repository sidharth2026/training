# Day 3 · Failure, retries and idempotency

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
