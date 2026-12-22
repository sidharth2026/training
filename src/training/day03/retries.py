"""A3.1 · The retry helper."""

import math
import random
from collections.abc import Callable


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
) -> T:
    if max_attempts < 1:
        raise ValueError(f"max_attempts must be at least 1, not {max_attempts}")
    if math.isnan(deadline_s) or deadline_s < 0:
        raise ValueError(f"deadline_s must be 0 or more, not {deadline_s}")
    for name, value in (("base_s", base_s), ("cap_s", cap_s)):
        if math.isnan(value) or value <= 0:
            raise ValueError(f"{name} must be above 0, not {value}")

    started = clock()
    attempt = 1
    bound = min(cap_s, base_s)
    while True:
        try:
            return operation()
        except Exception as exc:
            if attempt == max_attempts or not is_retryable(exc):
                raise
            wait = rng.uniform(0.0, bound)
            if clock() - started + wait > deadline_s:
                raise
        sleep(wait)
        attempt += 1
        bound = min(cap_s, bound * 2)
