"""SQLite TTL 快取（名稱→ID、ATC 等查詢結果），重啟後仍有效，加快重複查詢。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


class TTLCache:
    def __init__(self, path: Path | None) -> None:
        self._lock = threading.Lock()
        if path is None:
            self._db = sqlite3.connect(":memory:", check_same_thread=False)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT, exp REAL)")
        self._db.commit()

    def get(self, key: str) -> Any | None:
        with self._lock:
            row = self._db.execute("SELECT v, exp FROM kv WHERE k=?", (key,)).fetchone()
        if not row:
            return None
        v, exp = row
        if exp < time.time():
            return None
        return json.loads(v)

    def set(self, key: str, value: Any, ttl: int) -> None:
        if ttl <= 0:
            return
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO kv (k, v, exp) VALUES (?, ?, ?)",
                (key, json.dumps(value, ensure_ascii=False), time.time() + ttl),
            )
            self._db.commit()

    def purge(self) -> None:
        with self._lock:
            self._db.execute("DELETE FROM kv WHERE exp < ?", (time.time(),))
            self._db.commit()
