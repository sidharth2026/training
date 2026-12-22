# Day 3 · Failure, retries and idempotency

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
