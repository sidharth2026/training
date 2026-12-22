"""A3.1: acceptance tests for call_with_retries."""

import itertools
import math
import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TypedDict

import pytest
from hypothesis import given
from hypothesis import strategies as st

from training.day03 import retries

FAR_AWAY_S = 1e9
FINEST_STEP_S = 1 / 4096


class ProviderError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def is_temporary(error: Exception) -> bool:
    return isinstance(error, ProviderError) and error.status == 503


def temporary_errors(count: int) -> list[ProviderError]:
    return [ProviderError(503) for _ in range(count)]


class World:
    def __init__(
        self,
        outcomes: Iterable[object],
        *,
        durations: Iterable[float] = (),
        start: float = 1000.0,
    ) -> None:
        self.now = start
        self.log: list[str] = []
        self.waits: list[float] = []
        self.woke_at: list[float] = []
        self._outcomes = iter(outcomes)
        self._durations = itertools.chain(durations, itertools.repeat(0.0))

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.log.append("sleep")
        self.waits.append(seconds)
        self.now += seconds
        self.woke_at.append(self.now)

    def operation(self) -> object:
        self.log.append("call")
        self.now += next(self._durations)
        try:
            outcome = next(self._outcomes)
        except StopIteration:
            pytest.fail("operation was called after its last scripted outcome")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class ScriptedRandom(random.Random):
    def __init__(self, fractions: Iterable[float]) -> None:
        super().__init__()
        self._fractions = itertools.chain(fractions, itertools.repeat(0.5))

    def random(self) -> float:
        return next(self._fractions)


class Settings(TypedDict, total=False):
    max_attempts: int
    deadline_s: float
    base_s: float
    cap_s: float


def run(
    world: World,
    *,
    is_retryable: Callable[[Exception], bool] = is_temporary,
    max_attempts: int = 3,
    deadline_s: float = FAR_AWAY_S,
    rng: random.Random | None = None,
    base_s: float = 1.0,
    cap_s: float = 8.0,
) -> object:
    return retries.call_with_retries(
        world.operation,
        is_retryable=is_retryable,
        max_attempts=max_attempts,
        deadline_s=deadline_s,
        clock=world.clock,
        sleep=world.sleep,
        rng=random.Random(0) if rng is None else rng,
        base_s=base_s,
        cap_s=cap_s,
    )


def one_sleep_between(calls: int) -> list[str]:
    return ["call", *["sleep", "call"] * (calls - 1)]


def bound_of_wait(n: int, base_s: float, cap_s: float) -> float:
    return min(cap_s, base_s * 2.0 ** min(n, 1000))


def sixty_fourths(low: int, high: int) -> st.SearchStrategy[float]:
    return st.integers(low, high).map(lambda count: count / 64)


@dataclass(frozen=True)
class Timeline:
    start: float
    durations: list[float]
    fractions: list[float]
    base_s: float
    cap_s: float
    deadline_s: float
    waits_that_fit: list[float]


@st.composite
def timelines(draw: st.DrawFn) -> Timeline:
    retries = draw(st.integers(1, 6))
    durations = draw(st.lists(sixty_fourths(1, 128), min_size=retries, max_size=retries))
    fractions = draw(st.lists(sixty_fourths(0, 63), min_size=retries, max_size=retries))
    base_s = draw(sixty_fourths(1, 64))
    cap_s = draw(sixty_fourths(1, 256))
    waits = [fraction * bound_of_wait(n, base_s, cap_s) for n, fraction in enumerate(fractions)]
    rounds = [duration + wait for duration, wait in zip(durations, waits, strict=True)]
    wait_ends = list(itertools.accumulate(rounds, initial=0.0))
    fitting = draw(st.integers(0, retries))
    earliest = wait_ends[fitting]
    latest = wait_ends[fitting + 1] - FINEST_STEP_S if fitting < retries else earliest + 8.0
    steps = draw(st.integers(int(earliest / FINEST_STEP_S), int(latest / FINEST_STEP_S)))
    return Timeline(
        start=draw(sixty_fourths(-(2**26), 2**26)),
        durations=durations,
        fractions=fractions,
        base_s=base_s,
        cap_s=cap_s,
        deadline_s=steps * FINEST_STEP_S,
        waits_that_fit=waits[:fitting],
    )


seeds = st.integers(0, 2**32 - 1)
several_attempts = st.integers(2, 12)
base_seconds = st.floats(0.001, 10.0)
cap_seconds = st.floats(0.001, 60.0)


@given(failures=st.integers(0, 10), max_attempts=st.integers(1, 8))
def test_never_makes_more_than_max_attempts_calls(failures: int, max_attempts: int) -> None:
    world = World([*temporary_errors(failures), "receipt"])
    if failures < max_attempts:
        assert run(world, max_attempts=max_attempts) == "receipt"
    else:
        with pytest.raises(ProviderError):
            run(world, max_attempts=max_attempts)
    assert world.log == one_sleep_between(min(failures + 1, max_attempts))


@given(failures_before=st.integers(0, 5), attempts_left=st.integers(1, 5))
def test_never_retries_a_rejected_error(failures_before: int, attempts_left: int) -> None:
    rejected = ProviderError(422)
    world = World([*temporary_errors(failures_before), rejected, "receipt"])
    with pytest.raises(ProviderError) as caught:
        run(world, max_attempts=failures_before + 1 + attempts_left)
    assert caught.value is rejected
    assert world.log == one_sleep_between(failures_before + 1)


@given(timeline=timelines())
def test_never_sleeps_past_the_deadline(timeline: Timeline) -> None:
    max_attempts = len(timeline.durations) + 1
    world = World(
        temporary_errors(max_attempts), durations=timeline.durations, start=timeline.start
    )
    with pytest.raises(ProviderError):
        run(
            world,
            max_attempts=max_attempts,
            deadline_s=timeline.deadline_s,
            rng=ScriptedRandom(timeline.fractions),
            base_s=timeline.base_s,
            cap_s=timeline.cap_s,
        )
    assert all(woke_at - timeline.start <= timeline.deadline_s for woke_at in world.woke_at)
    assert world.waits == timeline.waits_that_fit
    assert world.log == one_sleep_between(len(timeline.waits_that_fit) + 1)


@given(seed=seeds, max_attempts=several_attempts, base_s=base_seconds, cap_s=cap_seconds)
def test_every_wait_is_within_the_bound_for_its_attempt(
    seed: int, max_attempts: int, base_s: float, cap_s: float
) -> None:
    world = World(temporary_errors(max_attempts))
    with pytest.raises(ProviderError):
        run(
            world,
            max_attempts=max_attempts,
            rng=random.Random(seed),
            base_s=base_s,
            cap_s=cap_s,
        )
    assert len(world.waits) == max_attempts - 1
    for n, wait in enumerate(world.waits):
        assert 0.0 <= wait <= bound_of_wait(n, base_s, cap_s)


@given(seed=seeds, max_attempts=several_attempts, base_s=base_seconds, cap_s=cap_seconds)
def test_waits_are_the_draws_of_the_given_rng(
    seed: int, max_attempts: int, base_s: float, cap_s: float
) -> None:
    world = World(temporary_errors(max_attempts))
    with pytest.raises(ProviderError):
        run(
            world,
            max_attempts=max_attempts,
            rng=random.Random(seed),
            base_s=base_s,
            cap_s=cap_s,
        )
    twin = random.Random(seed)
    assert world.waits == [
        twin.uniform(0.0, bound_of_wait(n, base_s, cap_s)) for n in range(max_attempts - 1)
    ]


@pytest.mark.parametrize("value", [None, 0, False, "", ()])
def test_returns_the_first_success_even_if_falsy(value: object) -> None:
    world = World([value, "a later value"])
    assert run(world) is value
    assert world.log == ["call"]


def test_recovers_after_temporary_failures() -> None:
    world = World([*temporary_errors(2), "receipt"])
    assert run(world, max_attempts=3) == "receipt"
    assert world.log == ["call", "sleep", "call", "sleep", "call"]


@pytest.mark.parametrize(
    ("statuses", "max_attempts", "deadline_s"),
    [
        pytest.param([503, 503, 503], 3, FAR_AWAY_S, id="out of attempts"),
        pytest.param([503, 503, 503], 5, 4.0, id="out of time"),
        pytest.param([503, 503, 422], 5, FAR_AWAY_S, id="not worth retrying"),
    ],
)
def test_raises_the_last_error_itself(
    statuses: list[int], max_attempts: int, deadline_s: float
) -> None:
    errors = [ProviderError(status) for status in statuses]
    world = World([*errors, "receipt"], durations=[1.0, 1.0, 1.0])
    with pytest.raises(ProviderError) as caught:
        run(
            world,
            max_attempts=max_attempts,
            deadline_s=deadline_s,
            rng=ScriptedRandom([0.5, 0.5, 0.5]),
        )
    assert caught.value is errors[-1]


def test_a_wait_ending_exactly_at_the_deadline_is_taken() -> None:
    world = World([ProviderError(503), "receipt"], durations=[0.25])
    assert run(world, deadline_s=0.75, rng=ScriptedRandom([0.5])) == "receipt"
    assert world.waits == [0.5]


@pytest.mark.parametrize("duration", [3.0, 10.0])
def test_time_spent_in_the_operation_counts_against_the_deadline(duration: float) -> None:
    error = ProviderError(503)
    world = World([error, "receipt"], durations=[duration])
    with pytest.raises(ProviderError) as caught:
        run(world, deadline_s=3.25, rng=ScriptedRandom([0.5]))
    assert caught.value is error
    assert world.log == ["call"]


def test_a_zero_deadline_still_makes_the_first_call() -> None:
    succeeding = World(["receipt"], durations=[2.0])
    assert run(succeeding, deadline_s=0.0) == "receipt"
    failing = World([ProviderError(503), "receipt"])
    with pytest.raises(ProviderError):
        run(failing, deadline_s=0.0, rng=ScriptedRandom([0.5]))
    assert failing.log == ["call"]


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_keyboard_interrupt_is_not_retried(kind: type[BaseException]) -> None:
    asked: list[Exception] = []

    def accept_everything(error: Exception) -> bool:
        asked.append(error)
        return True

    interrupt = kind()
    world = World([interrupt, "receipt"])
    with pytest.raises(kind) as caught:
        run(world, is_retryable=accept_everything)
    assert caught.value is interrupt
    assert world.log == ["call"]
    assert asked == []


@pytest.mark.parametrize(
    "invalid",
    [
        Settings(max_attempts=0),
        Settings(max_attempts=-1),
        Settings(deadline_s=-0.5),
        Settings(deadline_s=math.nan),
        Settings(base_s=0.0),
        Settings(base_s=-0.5),
        Settings(base_s=math.nan),
        Settings(cap_s=0.0),
        Settings(cap_s=-0.5),
        Settings(cap_s=math.nan),
    ],
    ids=str,
)
def test_rejects_invalid_settings_before_calling(invalid: Settings) -> None:
    world = World(["receipt"])
    with pytest.raises(ValueError):
        run(world, **invalid)
    assert world.log == []


def test_two_thousand_attempts_do_not_overflow() -> None:
    errors = temporary_errors(2000)
    world = World(errors)
    with pytest.raises(ProviderError) as caught:
        retries.call_with_retries(
            world.operation,
            is_retryable=is_temporary,
            max_attempts=2000,
            deadline_s=FAR_AWAY_S,
            clock=world.clock,
            sleep=world.sleep,
            rng=random.Random(7),
        )
    twin = random.Random(7)
    assert caught.value is errors[-1]
    assert world.waits == [twin.uniform(0.0, bound_of_wait(n, 0.1, 5.0)) for n in range(1999)]
