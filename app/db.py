"""Простой SQLite-кэш JSON-ответов с TTL."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Callable

from .config import DB_PATH

_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.execute("CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, ts REAL, payload TEXT)")
_conn.commit()

FOREVER = None


def get(key: str, ttl: float | None) -> Any | None:
    with _lock:
        row = _conn.execute("SELECT ts, payload FROM cache WHERE key=?", (key,)).fetchone()
    if not row:
        return None
    ts, payload = row
    if ttl is not None and time.time() - ts > ttl:
        return None
    return json.loads(payload)


def put(key: str, value: Any) -> None:
    with _lock:
        _conn.execute(
            "INSERT OR REPLACE INTO cache (key, ts, payload) VALUES (?, ?, ?)",
            (key, time.time(), json.dumps(value, ensure_ascii=False)),
        )
        _conn.commit()


def cached(key: str, ttl: float | None, fn: Callable[[], Any], force: bool = False) -> Any:
    if not force:
        v = get(key, ttl)
        if v is not None:
            return v
    try:
        v = fn()
    except Exception:
        # сеть недоступна — отдаём устаревший кэш, если есть
        stale = get(key, None)
        if stale is not None:
            return stale
        raise
    put(key, v)
    return v


def invalidate(prefix: str) -> None:
    with _lock:
        _conn.execute("DELETE FROM cache WHERE key LIKE ?", (prefix + "%",))
        _conn.commit()
