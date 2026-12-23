"""Budget-guarded escalation sampling: deterministic bps roll capped by a
real daily quota tracked in Redis.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import redis.asyncio as redis
import structlog
from redis.exceptions import RedisError

from common.determinism import deterministic_fraction
from common.metrics import adjudicator_budget_exhausted_total, adjudicator_daily_budget_used_ratio
from common.redis_flag import REDIS_TIMEOUT_SECONDS, RedisFlag

logger = structlog.get_logger()

_KEY_TTL_SECONDS = 172_800  # 2 days — generous margin past UTC midnight


class BudgetCounter:
    """Redis-backed daily escalation counter, keyed by UTC date so it ages
    out naturally."""

    def __init__(self, redis_url: str, key_prefix: str) -> None:
        self._client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        )
        self._key_prefix = key_prefix

    def _key(self, now: datetime) -> str:
        return f"{self._key_prefix}:{now:%Y-%m-%d}"

    async def current_count(self, now: datetime) -> int:
        value = await self._client.get(self._key(now))
        return int(value) if value is not None else 0

    async def increment(self, now: datetime) -> int:
        key = self._key(now)
        count = await self._client.incr(key)
        if count == 1:
            await self._client.expire(key, _KEY_TTL_SECONDS)
        return int(count)

    async def close(self) -> None:
        await self._client.aclose()


@dataclass(frozen=True)
class BudgetDecision:
    escalate: bool
    budget_exhausted: bool
    overflow_active: bool = False
    unavailable: bool = False


class BudgetGuard:
    """Decides whether an uncertain-band post gets real LLM adjudication,
    deterministic on post ID and capped by a Redis daily counter."""

    def __init__(
        self, counter: BudgetCounter, sample_bps: int, daily_cap: int, overflow_flag: RedisFlag
    ) -> None:
        self._counter = counter
        self._sample_bps = sample_bps
        self._daily_cap = daily_cap
        self._overflow_flag = overflow_flag

    async def decide(
        self, post_id: str, now: datetime | None = None, *, force: bool = False
    ) -> BudgetDecision:
        """Decide whether to escalate, counting it against the daily quota.

        force skips sampling, not the overflow flag or the daily cap. If Redis
        fails, the quota cannot be checked, so the post is not escalated.
        """
        try:
            return await self._decide(post_id, now or datetime.now(UTC), force)
        except RedisError as error:
            logger.warning("budget_guard_unavailable", error_type=type(error).__name__)
            return BudgetDecision(escalate=False, budget_exhausted=False, unavailable=True)

    async def _decide(self, post_id: str, now: datetime, force: bool) -> BudgetDecision:

        if await self._overflow_flag.is_active():
            return BudgetDecision(escalate=False, budget_exhausted=False, overflow_active=True)

        count = await self._counter.current_count(now)
        self._report_budget_used(count)
        if count >= self._daily_cap:
            adjudicator_budget_exhausted_total.inc()
            logger.warning("adjudicator_budget_exhausted", cap=self._daily_cap)
            return BudgetDecision(escalate=False, budget_exhausted=True)

        if not force and deterministic_fraction(post_id) * 10_000 >= self._sample_bps:
            return BudgetDecision(escalate=False, budget_exhausted=False)

        self._report_budget_used(await self._counter.increment(now))
        return BudgetDecision(escalate=True, budget_exhausted=False)

    def _report_budget_used(self, count: int) -> None:
        used = count / self._daily_cap if self._daily_cap > 0 else 1.0
        adjudicator_daily_budget_used_ratio.set(used)

    async def close(self) -> None:
        await self._counter.close()
        await self._overflow_flag.close()
