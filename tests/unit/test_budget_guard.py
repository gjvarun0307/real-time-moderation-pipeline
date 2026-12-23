from datetime import UTC, datetime

import pytest
import structlog
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from classifier.budget_guard import BudgetCounter, BudgetGuard
from common.metrics import adjudicator_daily_budget_used_ratio
from common.redis_flag import RedisFlag

_NOW = datetime(2026, 8, 24, tzinfo=UTC)


class FakeBudgetCounter:
    def __init__(self, initial_count: int = 0) -> None:
        self.count = initial_count
        self.increment_calls = 0

    async def current_count(self, now) -> int:
        return self.count

    async def increment(self, now) -> int:
        self.increment_calls += 1
        self.count += 1
        return self.count


class FakeOverflowFlag:
    def __init__(self, active: bool = False) -> None:
        self.active = active

    async def is_active(self) -> bool:
        return self.active


def _guard(counter, sample_bps, daily_cap, overflow_active=False):
    return BudgetGuard(counter, sample_bps, daily_cap, FakeOverflowFlag(overflow_active))


async def test_same_post_id_gives_the_same_outcome_every_time():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=10_000, daily_cap=1000)  # always in-sample

    first = await guard.decide("post-a", now=_NOW)
    counter2 = FakeBudgetCounter()
    guard2 = _guard(counter2, sample_bps=10_000, daily_cap=1000)
    second = await guard2.decide("post-a", now=_NOW)

    assert first.escalate == second.escalate is True


async def test_zero_bps_never_escalates():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=0, daily_cap=1000)

    decision = await guard.decide("any-post", now=_NOW)

    assert decision.escalate is False
    assert decision.budget_exhausted is False
    assert counter.increment_calls == 0


async def test_full_bps_always_escalates_and_increments():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=10_000, daily_cap=1000)

    decision = await guard.decide("any-post", now=_NOW)

    assert decision.escalate is True
    assert decision.budget_exhausted is False
    assert counter.increment_calls == 1


async def test_cap_exhausted_short_circuits_regardless_of_bps_roll():
    counter = FakeBudgetCounter(initial_count=1000)
    guard = _guard(counter, sample_bps=10_000, daily_cap=1000)  # bps would always escalate

    decision = await guard.decide("any-post", now=_NOW)

    assert decision.escalate is False
    assert decision.budget_exhausted is True
    assert counter.increment_calls == 0


async def test_sampled_out_posts_do_not_consume_quota():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=0, daily_cap=1000)

    await guard.decide("post-a", now=_NOW)
    await guard.decide("post-b", now=_NOW)

    assert counter.count == 0


async def test_overflow_active_short_circuits_regardless_of_bps_or_cap():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=10_000, daily_cap=1000, overflow_active=True)

    decision = await guard.decide("any-post", now=_NOW)

    assert decision.escalate is False
    assert decision.overflow_active is True
    assert decision.budget_exhausted is False
    assert counter.increment_calls == 0


async def test_overflow_inactive_behaves_exactly_as_before():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=10_000, daily_cap=1000, overflow_active=False)

    decision = await guard.decide("any-post", now=_NOW)

    assert decision.escalate is True
    assert decision.overflow_active is False


async def test_force_skips_sampling_but_not_cap():
    under = FakeBudgetCounter(initial_count=0)
    forced = await _guard(under, sample_bps=0, daily_cap=5).decide("x", now=_NOW, force=True)
    assert forced.escalate is True
    assert under.increment_calls == 1

    full = FakeBudgetCounter(initial_count=5)
    capped = await _guard(full, sample_bps=0, daily_cap=5).decide("x", now=_NOW, force=True)
    assert capped.escalate is False
    assert capped.budget_exhausted is True
    assert full.increment_calls == 0


async def test_force_still_respects_overflow():
    counter = FakeBudgetCounter()
    guard = _guard(counter, sample_bps=0, daily_cap=5, overflow_active=True)

    decision = await guard.decide("x", now=_NOW, force=True)

    assert decision.escalate is False
    assert decision.overflow_active is True
    assert counter.increment_calls == 0


async def test_reading_the_counter_reports_the_share_of_budget_used():
    adjudicator_daily_budget_used_ratio.set(0)
    guard = _guard(FakeBudgetCounter(initial_count=50), sample_bps=0, daily_cap=200)

    await guard.decide("x", now=_NOW)

    assert adjudicator_daily_budget_used_ratio._value.get() == 0.25


async def test_incrementing_the_counter_updates_the_share_of_budget_used():
    guard = _guard(FakeBudgetCounter(initial_count=50), sample_bps=10_000, daily_cap=200)

    await guard.decide("x", now=_NOW)

    assert adjudicator_daily_budget_used_ratio._value.get() == 51 / 200


async def test_zero_cap_reports_the_budget_as_used_up():
    guard = _guard(FakeBudgetCounter(), sample_bps=10_000, daily_cap=0)

    decision = await guard.decide("x", now=_NOW)

    assert decision.budget_exhausted is True
    assert adjudicator_daily_budget_used_ratio._value.get() == 1.0


async def _unreachable(*_args):
    raise RedisConnectionError("unreachable")


async def _timed_out(*_args):
    raise RedisTimeoutError("timed out")


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("failing", ["is_active", "current_count", "increment"])
@pytest.mark.parametrize("failure", [_unreachable, _timed_out])
async def test_redis_failure_means_unavailable_and_no_escalation(failing, force, failure):
    counter = FakeBudgetCounter()
    flag = FakeOverflowFlag()
    setattr(flag if failing == "is_active" else counter, failing, failure)
    guard = BudgetGuard(counter, 10_000, 1000, flag)

    with structlog.testing.capture_logs() as logs:
        decision = await guard.decide("post-a", now=_NOW, force=force)

    assert decision.unavailable is True
    assert decision.escalate is False
    assert decision.budget_exhausted is False
    assert [(e["event"], e["log_level"]) for e in logs] == [("budget_guard_unavailable", "warning")]
    assert set(logs[0]) == {"event", "log_level", "error_type"}


async def test_a_working_redis_is_not_reported_unavailable():
    decision = await _guard(FakeBudgetCounter(), 10_000, 1000).decide("x", now=_NOW)

    assert decision.unavailable is False


def test_redis_clients_have_short_timeouts():
    clients = [
        BudgetCounter("redis://localhost", "p")._client,
        RedisFlag("redis://localhost", "k", 30)._client,
    ]

    for client in clients:
        options = client.connection_pool.connection_kwargs
        assert (options["socket_timeout"], options["socket_connect_timeout"]) == (2, 2)
