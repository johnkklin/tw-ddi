"""掃描配對通道：手機、POS、序列埠橋接程式把條碼送進來，電腦端網頁即時收到（SSE）。

- 通道 ID + 通道 token 是一次性的「能力憑證」：只能送條碼/收這個通道的掃描結果，12 小時後失效
- 全部在記憶體，不落地、不寫紀錄（條碼可能來自藥袋 QR）
- 需以單一 worker 執行（run.py 已設定）
"""
from __future__ import annotations

import asyncio
import hmac
import json
import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from typing import AsyncIterator


@dataclass
class Channel:
    id: str
    token: str
    created: float = field(default_factory=time.time)
    last: float = field(default_factory=time.time)
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    recent: deque = field(default_factory=lambda: deque(maxlen=30))
    devices: int = 0


class ScanHub:
    def __init__(self, ttl_seconds: int = 12 * 3600, max_channels: int = 500) -> None:
        self.ttl = ttl_seconds
        self.max = max_channels
        self._ch: dict[str, Channel] = {}

    def _purge(self) -> None:
        now = time.time()
        for cid in [c.id for c in self._ch.values() if now - c.last > self.ttl and not c.subscribers]:
            self._ch.pop(cid, None)

    def create(self) -> Channel:
        self._purge()
        if len(self._ch) >= self.max:
            oldest = min(self._ch.values(), key=lambda c: c.last)
            self._ch.pop(oldest.id, None)
        c = Channel(id=secrets.token_urlsafe(6), token=secrets.token_urlsafe(18))
        self._ch[c.id] = c
        return c

    def get(self, cid: str, token: str) -> Channel | None:
        c = self._ch.get(cid)
        if not c or not token or not hmac.compare_digest(c.token, token):
            return None
        if time.time() - c.last > self.ttl:
            return None
        c.last = time.time()
        return c

    async def publish(self, c: Channel, event: dict) -> None:
        c.recent.append(event)
        for q in list(c.subscribers):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass

    async def stream(self, c: Channel, keepalive: float = 15.0) -> AsyncIterator[str]:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        c.subscribers.add(q)
        try:
            yield "event: ready\ndata: {}\n\n"
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=keepalive)
                    yield f"event: scan\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    c.last = time.time()
                    yield ": keepalive\n\n"
        finally:
            c.subscribers.discard(q)
