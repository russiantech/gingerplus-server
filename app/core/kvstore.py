"""Durable, multi-process key/value store used as the Redis replacement.

Why: an in-memory dict is private to one worker and is lost on every restart, so with Redis down a verification code issued by
worker A is invisible to worker B, and a restart logs everybody out. This store keeps the same Redis-style API (get/set/incr/
expire/ttl/delete/exists with TTLs) in a small SQLite file (WAL mode) that every worker and every restart shares. It needs no
server, no extra package and works on any cPanel account. Writes are atomic across processes (BEGIN IMMEDIATE).
"""
import asyncio
import logging
import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("kvstore")
MAX_ROWS = 50_000
SWEEP_EVERY = 60.0


def default_path() -> str:
    from app.core.config import settings
    return settings.FALLBACK_KV_PATH or str(Path(__file__).resolve().parents[2] / "var" / "kv.sqlite3")


class SqliteKV:
    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._db: sqlite3.Connection | None = None
        self._last_sweep = 0.0

    # ── connection ───────────────────────────────────────────────
    def _conn(self) -> sqlite3.Connection:
        if self._db is None:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, timeout=5, isolation_level=None, check_same_thread=False)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=NORMAL")
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL, exp REAL)")
            db.execute("CREATE INDEX IF NOT EXISTS kv_exp ON kv(exp)")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._db = db
        return self._db

    def _sweep(self, db: sqlite3.Connection, now: float) -> None:
        if now - self._last_sweep < SWEEP_EVERY:
            return
        self._last_sweep = now
        db.execute("DELETE FROM kv WHERE exp IS NOT NULL AND exp <= ?", (now,))
        n = db.execute("SELECT COUNT(*) FROM kv").fetchone()[0]
        if n > MAX_ROWS:  # runaway protection: drop the soonest-to-expire rows first
            db.execute("DELETE FROM kv WHERE k IN (SELECT k FROM kv ORDER BY COALESCE(exp, 9e18) LIMIT ?)", (n - MAX_ROWS,))

    def _run(self, fn):
        with self._lock:
            try:
                db = self._conn()
                self._sweep(db, time.time())
                return fn(db)
            except sqlite3.DatabaseError:
                self._db = None  # corrupt / locked file: reopen on the next call, let the caller degrade
                raise

    # ── sync primitives (executed in a worker thread) ────────────
    @staticmethod
    def _live(db: sqlite3.Connection, key: str):
        row = db.execute("SELECT v, exp FROM kv WHERE k = ?", (key,)).fetchone()
        if row and row[1] is not None and row[1] <= time.time():
            db.execute("DELETE FROM kv WHERE k = ?", (key,))
            return None
        return row

    def _get(self, key):
        return self._run(lambda db: (r := self._live(db, key)) and r[0])

    def _set(self, key, value, ex):
        exp = time.time() + ex if ex else None
        self._run(lambda db: db.execute("INSERT INTO kv(k, v, exp) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v, exp=excluded.exp", (key, str(value), exp)))
        return True

    def _exists(self, keys):
        return self._run(lambda db: sum(1 for k in keys if self._live(db, k)))

    def _ttl(self, key):
        def f(db):
            r = self._live(db, key)
            if not r:
                return -2
            return -1 if r[1] is None else max(int(r[1] - time.time()), 0)
        return self._run(f)

    def _delete(self, keys):
        def f(db):
            n = 0
            for k in keys:
                n += db.execute("DELETE FROM kv WHERE k = ?", (k,)).rowcount
            return n
        return self._run(f)

    def _incr(self, key):
        def f(db):
            db.execute("BEGIN IMMEDIATE")  # cross-process atomic read-modify-write
            try:
                r = self._live(db, key)
                val = (int(r[0]) if r else 0) + 1
                db.execute("INSERT INTO kv(k, v, exp) VALUES(?,?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, str(val), r[1] if r else None))
                db.execute("COMMIT")
                return val
            except Exception:
                db.execute("ROLLBACK")
                raise
        return self._run(f)

    def _expire(self, key, seconds):
        return self._run(lambda db: db.execute("UPDATE kv SET exp = ? WHERE k = ? AND (exp IS NULL OR exp > ?)", (time.time() + seconds, key, time.time())).rowcount > 0)

    # ── async API (same shape as redis.asyncio) ──────────────────
    async def ping(self) -> bool: return True
    async def get(self, key: str) -> str | None: return await asyncio.to_thread(self._get, key)
    async def set(self, key: str, value: Any, ex: int | None = None) -> bool: return await asyncio.to_thread(self._set, key, value, ex)
    async def exists(self, *keys: str) -> int: return await asyncio.to_thread(self._exists, keys)
    async def ttl(self, key: str) -> int: return await asyncio.to_thread(self._ttl, key)
    async def delete(self, *keys: str) -> int: return await asyncio.to_thread(self._delete, keys)
    async def incr(self, key: str) -> int: return await asyncio.to_thread(self._incr, key)
    async def expire(self, key: str, seconds: int) -> bool: return await asyncio.to_thread(self._expire, key, seconds)
    async def aclose(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None


def make_durable_store() -> SqliteKV | None:
    """Return a working SqliteKV, trying the configured path then the system temp dir. None if neither is writable."""
    for path in (default_path(), os.path.join(tempfile.gettempdir(), "sr-kv.sqlite3")):
        try:
            kv = SqliteKV(path)
            kv._run(lambda db: db.execute("SELECT 1"))
            return kv
        except Exception as exc:
            log.warning("Durable fallback store unavailable at %s (%s)", path, exc.__class__.__name__)
    return None
