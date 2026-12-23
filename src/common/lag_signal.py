"""A consumer lag figure shared through Redis."""

import redis.asyncio as redis

from common.redis_flag import REDIS_TIMEOUT_SECONDS


class LagSignal:
    """One lag value with an expiry, so a writer that stops publishing
    leaves no stale figure behind."""

    def __init__(self, redis_url: str, key: str, ttl_seconds: float) -> None:
        self._client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        )
        self._key = key
        self._ttl_seconds = ttl_seconds

    async def publish(self, lag: int) -> None:
        await self._client.set(self._key, lag, ex=int(self._ttl_seconds))

    async def read(self) -> int | None:
        """Returns the published lag, or None if it is absent or not an integer."""
        value = await self._client.get(self._key)
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            return None

    async def close(self) -> None:
        await self._client.aclose()
