# Brief: call_with_retries (A3.1)

## Context
A bookshop's order API calls a payment provider over the network. Some failures are temporary
(a timeout, a 503) and worth another try. Others (a 422) will fail the same way every time.
This helper is the one place that retries. Python 3.12, standard library only.

## Goal
A function that calls an operation until it succeeds, fails in a way that is not worth retrying,
or runs out of attempts or time. It waits between attempts with exponential backoff and full
jitter.

## Interface
In `training.day03.retries`:

```python
def call_with_retries[T](
    operation: Callable[[], T],
    *,
    is_retryable: Callable[[Exception], bool],
    max_attempts: int,
    deadline_s: float,
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    rng: random.Random,
    base_s: float = 0.1,
    cap_s: float = 5.0,
) -> T
```

- `clock` returns monotonic seconds, from any starting point. Production passes `time.monotonic`
  and `time.sleep`; tests pass fakes.
- `max_attempts` counts every call, including the first.
- `deadline_s` is measured from the moment `call_with_retries` is called.
- "Wait n" is the wait before retry n, counting from 0: wait 0 comes between calls 1 and 2.

## Invariants
1. `operation` is called at least once and at most `max_attempts` times.
2. An error that `is_retryable` rejects is raised at once: no more calls, no sleep.
3. No wait is planned to end after the deadline. `sleep(wait)` is called only if the time already elapsed plus
   `wait` is at most `deadline_s`. Otherwise the error is raised at once, without sleeping. Time
   spent inside `operation` counts as elapsed.
4. Wait n is `rng.uniform(0.0, min(cap_s, base_s * 2**n))`, with one draw per wait. It is
   therefore between 0 and that bound.
5. `sleep` is called exactly once between two calls, never before the first or after the last.
6. The first value `operation` returns is the result, whatever it is, including `None` and `0`.
7. Giving up raises the last error itself: the same object, not wrapped in another.
8. Only `Exception` is handled. `KeyboardInterrupt` and `SystemExit` pass straight through, and
   `is_retryable` is not asked about them.
9. Invalid settings raise `ValueError` before `operation` is called: `max_attempts` below 1,
   `deadline_s` negative, `base_s` or `cap_s` not above 0, or `deadline_s`, `base_s` or `cap_s`
   being NaN.

## Non-goals
- No interrupting an operation that is still running at the deadline. Its own timeout does that.
- No knowledge of HTTP or SQL: the caller decides through `is_retryable`.
- No support for `Retry-After`. No async version, no decorator, no logging.
- No making an unsafe operation safe: the caller only passes operations that can be repeated.

## Acceptance tests (the names are binding)
Property tests, with Hypothesis:
- test_never_makes_more_than_max_attempts_calls
- test_never_retries_a_rejected_error
- test_never_sleeps_past_the_deadline
- test_every_wait_is_within_the_bound_for_its_attempt
- test_waits_are_the_draws_of_the_given_rng

Example tests:
- test_returns_the_first_success_even_if_falsy
- test_recovers_after_temporary_failures
- test_raises_the_last_error_itself
- test_a_wait_ending_exactly_at_the_deadline_is_taken
- test_time_spent_in_the_operation_counts_against_the_deadline
- test_a_zero_deadline_still_makes_the_first_call
- test_keyboard_interrupt_is_not_retried
- test_rejects_invalid_settings_before_calling
- test_two_thousand_attempts_do_not_overflow

## Target list (how I will attack it)
- a helper that never waits, or always waits the maximum: both respect the upper bound
- `2.0 ** n` raises OverflowError from n = 1024
- a NaN deadline: every comparison with it is false, so the deadline would never apply
- a clock that does not start at 0
- an operation so slow that the deadline has passed when it fails
- the first error is retryable and a later one is not

## Constraints
`mypy --strict` and ruff clean, line length 100. No test calls a real `sleep` or reads a real
clock. No new dependencies. Each file starts with a one-line docstring that names the exercise,
and has no other comments or docstrings. `tests/day03/__init__.py` is empty.

## Done means
`make check` passes. Every acceptance test exists under its exact name. Nothing has changed
outside `src/training/day03/retries.py`, `tests/day03/test_retries.py` and
`tests/day03/__init__.py`.
