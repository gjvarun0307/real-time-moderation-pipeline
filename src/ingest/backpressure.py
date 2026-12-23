import asyncio

import structlog

from common.determinism import deterministic_fraction
from common.metrics import ingest_dropped_total, ingest_queue_depth, ingest_sample_rate

logger = structlog.get_logger()


def sample_tier(utilization: float) -> tuple[str, float]:
    if utilization < 0.70:
        return "NORMAL", 1.00
    if utilization < 0.85:
        return "DEGRADED", 0.50
    if utilization < 0.95:
        return "HEAVY", 0.20
    return "CRITICAL", 0.05


def lag_multiplier(lag: int | None) -> float:
    """Factor to apply to the sampling rate for a given consumer lag."""
    if lag is None or lag < 200:
        return 1.0
    if lag < 1000:
        return 0.5
    if lag < 3000:
        return 0.2
    return 0.05


class AdaptiveQueue[T]:
    """Bounded queue with deterministic sampling that admits fewer items
    as it fills, rather than blocking or growing unbounded.
    """

    def __init__(self, maxsize: int, sample_rate_floor: float = 1.0) -> None:
        self.queue: asyncio.Queue[T] = asyncio.Queue(maxsize=maxsize)
        self._maxsize = maxsize
        self._sample_rate_floor = sample_rate_floor
        self._current_tier = "NORMAL"
        self._lag_multiplier = 1.0

    def set_lag_multiplier(self, m: float) -> None:
        """Scales the sample rate floor for all later offers."""
        self._lag_multiplier = m

    def offer(self, key: str, item: T) -> bool:
        """Admits or drops `item`, keyed deterministically on `key` so
        the same key always gets the same decision at a given
        utilization tier. Returns whether it was admitted.
        """
        utilization = self.queue.qsize() / self._maxsize
        tier, tier_rate = sample_tier(utilization)
        # the configured floor is an unconditional cap; tier-based
        # sampling can still push the rate lower if the queue itself
        # is under pressure, but never higher than the floor
        unlagged_rate = min(self._sample_rate_floor, tier_rate)
        rate = min(self._sample_rate_floor * self._lag_multiplier, tier_rate)
        ingest_sample_rate.set(rate)

        if tier != self._current_tier:
            logger.warning(
                "ingest_sample_tier_transition",
                from_tier=self._current_tier,
                to_tier=tier,
                utilization=round(utilization, 3),
                sample_rate=rate,
            )
            self._current_tier = tier

        fraction = deterministic_fraction(key)
        if fraction >= rate:
            reason = "sample_lag" if fraction < unlagged_rate else f"sample_{tier.lower()}"
            ingest_dropped_total.labels(reason=reason).inc()
            return False

        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            ingest_dropped_total.labels(reason="queue_full").inc()
            return False

        ingest_queue_depth.set(self.queue.qsize())
        return True
