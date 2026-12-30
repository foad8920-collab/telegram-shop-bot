import asyncio
import logging
import time
from typing import Optional
from redis.asyncio import Redis
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.redis import RedisStorage
from bot.misc import EnvKeys

# Expire FSM state/data after an hour of inactivity so abandoned conversations do not accumulate in Redis.
# RedisStorage applies these in the same SET that writes the value, so the TTL costs no extra round-trip.
FSM_TTL = 3600
# v81: a hung Redis must never hang a button press. Every FSM operation
# gets a hard 2s ceiling and falls back to in-process memory, so flows
# that depend on state (order rejection reason, etc.) keep working
# during an outage instead of the update being dropped entirely.
FSM_OP_TIMEOUT = 2.0


class ResilientRedisStorage(RedisStorage):
    """RedisStorage that degrades to MemoryStorage on any Redis failure.

    Subclasses RedisStorage so isinstance checks (cache init reusing
    storage.redis) keep working unchanged.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._fallback = MemoryStorage()
        self._last_warn = 0.0

    def _warn(self, op, exc):
        now = time.monotonic()
        if now - self._last_warn >= 60:
            self._last_warn = now
            logging.warning(
                "Redis FSM %s failed (%s) - using in-memory fallback", op, exc)

    async def _run(self, op, coro_factory, fallback_factory):
        # Factories, not coroutines: creating the fallback coroutine
        # eagerly and never awaiting it on Redis success raised
        # "coroutine was never awaited" on every FSM read (v303).
        try:
            return await asyncio.wait_for(
                coro_factory(), FSM_OP_TIMEOUT)
        except Exception as exc:
            self._warn(op, exc)
            return await fallback_factory()

    async def get_state(self, key):
        return await self._run(
            "get_state", lambda: super().get_state(key),
            lambda: self._fallback.get_state(key))

    async def set_state(self, key, state=None):
        # Mirror to fallback too so a mid-flow outage keeps the state.
        await self._fallback.set_state(key, state)
        return await self._run(
            "set_state", lambda: super().set_state(key, state),
            lambda: asyncio.sleep(0))

    async def get_data(self, key):
        return await self._run(
            "get_data", lambda: super().get_data(key),
            lambda: self._fallback.get_data(key))

    async def set_data(self, key, data):
        await self._fallback.set_data(key, data)
        return await self._run(
            "set_data", lambda: super().set_data(key, data),
            lambda: asyncio.sleep(0))

    async def update_data(self, key, data):
        await self._fallback.update_data(key, data)
        return await self._run(
            "update_data", lambda: super().update_data(key, data),
            lambda: self._fallback.get_data(key))


async def get_redis_storage() -> Optional[RedisStorage]:
    """
    Create Redis storage with proper configuration.
    Returns None if Redis is disabled or not reachable.

    The connection is verified with a PING before the storage is handed back.
    """
    if EnvKeys.REDIS_ENABLED != "1":
        logging.info("Redis is disabled via REDIS_ENABLED=0")
        return None

    redis = None
    use_ssl = getattr(EnvKeys, "REDIS_SSL", "0") == "1"
    try:
        # Upstash/cloud Redis requires TLS. Enable via REDIS_SSL=1 in .env.
        redis = Redis(
            host=EnvKeys.REDIS_HOST,
            port=EnvKeys.REDIS_PORT,
            db=EnvKeys.REDIS_DB,
            password=EnvKeys.REDIS_PASSWORD,
            decode_responses=False,
            socket_connect_timeout=2,
            socket_timeout=2,
            retry_on_timeout=False,
            health_check_interval=30,
            ssl=use_ssl,
        )

        await asyncio.wait_for(redis.ping(), FSM_OP_TIMEOUT)

        storage = ResilientRedisStorage(
            redis=redis,
            state_ttl=FSM_TTL,
            data_ttl=FSM_TTL,
        )

        logging.info(f"Redis storage configured: {EnvKeys.REDIS_HOST}:{EnvKeys.REDIS_PORT}")
        return storage

    except Exception as e:
        logging.error(
            "Redis at %s:%s is unreachable (%s) - falling back to in-memory storage",
            EnvKeys.REDIS_HOST, EnvKeys.REDIS_PORT, e,
        )
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                pass
        return None
