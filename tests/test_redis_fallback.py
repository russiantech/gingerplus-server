import asyncio

import fakeredis.aioredis
import pytest

from app.core import redis as R
from app.core.kvstore import SqliteKV


class Dead:
    async def ping(self): raise ConnectionError("down")
    async def get(self, *a, **k): raise ConnectionError("down")
    async def set(self, *a, **k): raise ConnectionError("down")
    async def incr(self, *a, **k): raise ConnectionError("down")
    async def delete(self, *a, **k): raise ConnectionError("down")
    async def exists(self, *a, **k): raise ConnectionError("down")
    async def ttl(self, *a, **k): raise ConnectionError("down")
    async def expire(self, *a, **k): raise ConnectionError("down")
    async def aclose(self): pass


def make(primary, tmp_path):
    r = R.ResilientRedis(primary)
    r._fb.durable = SqliteKV(str(tmp_path / "kv.sqlite3"))
    return r


@pytest.mark.asyncio
async def test_sqlite_kv_basics_and_ttl(tmp_path):
    kv = SqliteKV(str(tmp_path / "a.sqlite3"))
    await kv.set("k", "v", ex=1)
    assert await kv.get("k") == "v" and await kv.exists("k") == 1 and 0 <= await kv.ttl("k") <= 1
    assert await kv.incr("n") == 1 and await kv.incr("n") == 2
    await asyncio.sleep(1.1)
    assert await kv.get("k") is None and await kv.ttl("k") == -2
    assert await kv.delete("n") == 1


@pytest.mark.asyncio
async def test_shared_between_instances(tmp_path):
    a, b = SqliteKV(str(tmp_path / "s.sqlite3")), SqliteKV(str(tmp_path / "s.sqlite3"))
    await a.set("code", "123456", ex=60)
    assert await b.get("code") == "123456"
    res = await asyncio.gather(*[a.incr("c") if i % 2 else b.incr("c") for i in range(40)])
    assert sorted(res) == list(range(1, 41))


@pytest.mark.asyncio
async def test_redis_down_never_raises_and_is_fast(tmp_path):
    r = make(Dead(), tmp_path)
    await r.set("x", "1", ex=30)
    assert await r.get("x") == "1" and await r.incr("hits") == 1 and r.using_fallback
    assert await r.delete("x") >= 1 and await r.get("x") is None


@pytest.mark.asyncio
async def test_no_redis_configured(tmp_path):
    r = make(None, tmp_path)
    await r.set("a", "b", ex=10)
    assert await r.get("a") == "b" and await r.ping() is False


@pytest.mark.asyncio
async def test_recovery_and_readthrough(tmp_path):
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)

    class Flaky(Dead):
        broken = True
        def __getattribute__(self, n):
            if n.startswith("_") or n == "broken" or Flaky.broken:
                return object.__getattribute__(self, n)
            return getattr(fake, n)

    p = Flaky()
    r = make(p, tmp_path)
    await r.set("during", "outage", ex=60)
    assert r.using_fallback
    Flaky.broken = False
    r._next_probe = 0
    await r.get("zzz")           # triggers background probe
    await asyncio.sleep(0.1)
    assert not r.using_fallback
    assert await r.get("during") == "outage"   # written while down, still readable
    await r.delete("during")
    assert await r.get("during") is None
    Flaky.broken = True


def test_decrypt_survives_key_moves(monkeypatch):
    from app.core import crypto
    from app.core.config import settings
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", "", raising=False)
    monkeypatch.setattr(settings, "ENCRYPTION_KEYS_OLD", "", raising=False)
    tok = crypto.encrypt("sk_test_abc")            # encrypted with SECRET_KEY
    monkeypatch.setattr(settings, "ENCRYPTION_KEY", "a-new-explicit-key", raising=False)
    assert crypto.decrypt(tok) == "sk_test_abc"    # still readable via the SECRET_KEY candidate
    monkeypatch.setattr(settings, "SECRET_KEY", "another-secret", raising=False)
    assert crypto.decrypt(tok) is None             # truly lost -> treated as not configured, no crash
    monkeypatch.setattr(settings, "ENCRYPTION_KEYS_OLD", settings.__class__.model_fields["SECRET_KEY"].default or "x", raising=False)
