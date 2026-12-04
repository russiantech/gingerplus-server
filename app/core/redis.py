"""Redis access that never takes the app down.

`get_redis()` returns a `ResilientRedis` with a three-level chain:

  1. Redis            – used whenever it is reachable.
  2. SqliteKV (file)  – shared by every worker/restart; used when Redis is absent (REDIS_URL empty) or down. Codes, sessions and
                        rate limits keep working across workers, with no downtime and no data loss on restart.
  3. MemoryStore      – last resort if even the file cannot be written.

A circuit breaker opens on the first failure; recovery is probed in the background, so no request ever waits on a dead Redis.
Anything written to the fallback while Redis was down is still honoured after Redis returns (read-through on miss).
"""
import asyncio
import logging
import random
import time
from typing import Any

from redis.asyncio import Redis

from app.core.config import settings
from app.core.kvstore import make_durable_store

log = logging.getLogger("redis")
BACKOFF_START, BACKOFF_MAX = 15.0, 120.0
CALL_TIMEOUT = 1.5  # seconds a single Redis call may take before we treat it as down


class MemoryStore:
    """Minimal async subset of the Redis API with TTL support (per-process, last resort)."""

    def __init__(self) -> None:
        self._d: dict[str, tuple[str, float | None]] = {}

    def _live(self, key: str) -> tuple[str, float | None] | None:
        item = self._d.get(key)
        if item and item[1] is not None and item[1] <= time.time():
            self._d.pop(key, None)
            return None
        return item

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> str | None:
        item = self._live(key)
        return item[0] if item else None

    async def set(self, key: str, value: Any, ex: int | None = None) -> bool:
        if len(self._d) > 20_000:  # bounded: drop expired, then oldest
            now = time.time()
            self._d = {k: v for k, v in self._d.items() if v[1] is None or v[1] > now}
            while len(self._d) > 20_000:
                self._d.pop(next(iter(self._d)))
        self._d[key] = (str(value), time.time() + ex if ex else None)
        return True

    async def exists(self, *keys: str) -> int:
        return sum(1 for k in keys if self._live(k))

    async def ttl(self, key: str) -> int:
        item = self._live(key)
        if not item:
            return -2
        return -1 if item[1] is None else max(int(item[1] - time.time()), 0)

    async def delete(self, *keys: str) -> int:
        return sum(1 for k in keys if self._d.pop(k, None) is not None)

    async def incr(self, key: str) -> int:
        item = self._live(key)
        val = int(item[0]) + 1 if item else 1
        self._d[key] = (str(val), item[1] if item else None)
        return val

    async def expire(self, key: str, seconds: int) -> bool:
        item = self._live(key)
        if not item:
            return False
        self._d[key] = (item[0], time.time() + seconds)
        return True

    async def aclose(self) -> None:
        return None


class _Fallback:
    """Durable file store with an in-memory safety net: if a file operation fails, that single call is served from memory."""

    def __init__(self) -> None:
        self.durable = make_durable_store()
        self.memory = MemoryStore()

    async def call(self, name: str, *args: Any, **kwargs: Any) -> Any:
        if self.durable is not None:
            try:
                return await getattr(self.durable, name)(*args, **kwargs)
            except Exception as exc:
                log.warning("Durable fallback failed (%s) — serving from memory", exc.__class__.__name__)
        return await getattr(self.memory, name)(*args, **kwargs)

    async def aclose(self) -> None:
        if self.durable is not None:
            await self.durable.aclose()


class ResilientRedis:
    def __init__(self, primary: Any | None) -> None:
        self._primary = primary
        self._fb = _Fallback()
        self._down = False            # circuit open?
        self._next_probe = 0.0
        self._backoff = BACKOFF_START
        self._probing = False
        self._dirty = False           # something was written to the fallback while Redis was down
        self._probe_task: asyncio.Task | None = None

    # ── state ────────────────────────────────────────────────────
    @property
    def using_fallback(self) -> bool:
        return self._primary is None or self._down

    def _trip(self, exc: Exception) -> None:
        if not self._down:
            log.warning("Redis unavailable (%s) — switching to the shared local store (no downtime)", exc.__class__.__name__)
        self._down = True
        self._next_probe = time.time() + self._backoff * random.uniform(0.8, 1.2)

    async def _probe(self) -> None:
        try:
            await asyncio.wait_for(self._primary.ping(), CALL_TIMEOUT)
            self._down, self._backoff = False, BACKOFF_START
            log.warning("Redis is back — resuming normal operation")
        except Exception:
            self._backoff = min(self._backoff * 2, BACKOFF_MAX)
            self._next_probe = time.time() + self._backoff * random.uniform(0.8, 1.2)
        finally:
            self._probing = False

    def _maybe_probe(self) -> None:
        if self._down and not self._probing and time.time() >= self._next_probe:
            self._probing = True
            try:
                self._probe_task = asyncio.get_running_loop().create_task(self._probe())
            except RuntimeError:  # no running loop (should not happen in a request)
                self._probing = False

    # ── dispatch ─────────────────────────────────────────────────
    async def _primary_call(self, name: str, *args: Any, **kwargs: Any) -> tuple[bool, Any]:
        try:
            return True, await asyncio.wait_for(getattr(self._primary, name)(*args, **kwargs), CALL_TIMEOUT)
        except Exception as exc:  # refused, timeout, auth, DNS, protocol… never bubbles up to a request
            self._trip(exc)
            return False, None

    async def _read(self, name: str, miss: Any, *args: Any) -> Any:
        if self._primary is not None:
            self._maybe_probe()
            if not self._down:
                ok, val = await self._primary_call(name, *args)
                if ok and (not self._dirty or val != miss):
                    return val
        return await self._fb.call(name, *args)  # Redis down, or a miss that may live in the fallback

    async def _write(self, name: str, *args: Any, **kwargs: Any) -> Any:
        if self._primary is not None:
            self._maybe_probe()
            if not self._down:
                ok, val = await self._primary_call(name, *args, **kwargs)
                if ok:
                    return val
        self._dirty = True
        return await self._fb.call(name, *args, **kwargs)

    async def ping(self) -> bool:
        return not self.using_fallback

    async def get(self, key: str) -> str | None: return await self._read("get", None, key)
    async def exists(self, *keys: str) -> int: return await self._read("exists", 0, *keys)
    async def ttl(self, key: str) -> int: return await self._read("ttl", -2, key)
    async def set(self, key: str, value: Any, ex: int | None = None) -> bool: return await self._write("set", key, value, ex=ex)
    async def incr(self, key: str) -> int: return await self._write("incr", key)
    async def expire(self, key: str, seconds: int) -> bool: return await self._write("expire", key, seconds)

    async def delete(self, *keys: str) -> int:
        n = 0
        if self._primary is not None:
            self._maybe_probe()
            if not self._down:
                ok, val = await self._primary_call("delete", *keys)
                n = val if ok else 0
        if self._dirty or self.using_fallback:  # also clear any copy that was written during an outage
            n += await self._fb.call("delete", *keys)
        return n

    async def aclose(self) -> None:
        if self._probe_task and not self._probe_task.done():
            self._probe_task.cancel()
        if self._primary is not None:
            try:
                await self._primary.aclose()
            except Exception:  # pragma: no cover
                pass
        await self._fb.aclose()


_redis: ResilientRedis | None = None


def get_redis() -> ResilientRedis:
    global _redis
    if _redis is None:
        client = None
        import os
        local_default = settings.REDIS_URL.startswith(("redis://localhost", "redis://127.0.0.1"))
        if settings.REDIS_URL and not (os.getenv("VERCEL") and local_default):  # localhost can never exist on serverless
            try:
                client = Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=1.5, socket_timeout=2, health_check_interval=30, retry_on_timeout=False)
            except Exception as exc:
                log.warning("Invalid REDIS_URL (%s) — using the local shared store", exc.__class__.__name__)
        _redis = ResilientRedis(client)
    return _redis


def set_redis(client: Any | None) -> None:
    """Override (used by tests)."""
    global _redis
    _redis = ResilientRedis(client) if client is not None else None


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
