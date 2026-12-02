"""Optional shared Redis cache. Cache outages never block source-of-truth reads."""
from __future__ import annotations

import json
import logging
import os
from typing import Any

try:
    from redis.asyncio import Redis
    from redis.exceptions import RedisError
except ImportError:  # Keep Redis optional for existing local installations.
    Redis = None

    class RedisError(Exception):
        pass

log = logging.getLogger("fresh_produce_cache")


async def open_cache() -> Redis | None:
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        return None
    if Redis is None:
        log.warning("REDIS_URL is set but redis-py is not installed; shared cache disabled")
        return None
    client = Redis.from_url(
        url,
        decode_responses=True,
        max_connections=int(os.getenv("REDIS_POOL_MAX", "20")),
        socket_connect_timeout=1,
        socket_timeout=1,
        health_check_interval=30,
    )
    try:
        await client.ping()
        return client
    except RedisError as exc:
        log.warning("Shared cache unavailable (%s); continuing with PostgreSQL", type(exc).__name__)
        await client.aclose()
        return None


async def get_json(cache: Redis | None, key: str) -> Any | None:
    if cache is None:
        return None
    try:
        value = await cache.get(key)
        return json.loads(value) if value else None
    except (RedisError, ValueError, TypeError) as exc:
        log.warning("Shared cache read failed (%s)", type(exc).__name__)
        return None


async def set_json(cache: Redis | None, key: str, value: Any, ttl_seconds: int) -> None:
    if cache is None:
        return
    try:
        await cache.set(key, json.dumps(value, separators=(",", ":"), default=str), ex=ttl_seconds)
    except (RedisError, TypeError, ValueError) as exc:
        log.warning("Shared cache write failed (%s)", type(exc).__name__)


async def delete_keys(cache: Redis | None, *keys: str) -> None:
    if cache is None or not keys:
        return
    try:
        await cache.delete(*keys)
    except RedisError as exc:
        log.warning("Shared cache invalidation failed (%s)", type(exc).__name__)
