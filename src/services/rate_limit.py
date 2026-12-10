import logging

import redis.asyncio as aioredis

from src.config import settings

logger = logging.getLogger(__name__)


async def hit(key: str, window_seconds: int) -> int | None:
    """Atomically count one hit on `key` within a fixed window.

    The window starts at the first hit (SET NX EX) and the count is incremented in the
    same MULTI/EXEC, so a key can never be left without a TTL and concurrent callers
    each get a distinct count. Returns None when Redis is unavailable (callers fail open).
    """
    try:
        client = aioredis.from_url(settings.REDIS_URL)
        try:
            async with client.pipeline(transaction=True) as pipe:
                pipe.set(key, 0, ex=window_seconds, nx=True)
                pipe.incr(key)
                results = await pipe.execute()
            return int(results[1])
        finally:
            await client.aclose()
    except Exception:
        logger.warning("Rate limiter unavailable for %s; failing open.", key, exc_info=True)
        return None


async def reset(key: str) -> None:
    try:
        client = aioredis.from_url(settings.REDIS_URL)
        try:
            await client.delete(key)
        finally:
            await client.aclose()
    except Exception:
        logger.warning("Rate limiter unavailable resetting %s.", key, exc_info=True)
