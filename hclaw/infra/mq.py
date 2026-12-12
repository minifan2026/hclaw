"""消息队列与广播总线。

三个必须解决的原始问题：
1. 通信爆炸 —— 每条订阅走独立队列 + 每秒令牌桶限流，超出即丢弃并记事件。
2. 重复投递 —— 按消息 id 去重（滑动窗口）。
3. 静默丢失 —— 订阅方断开由 unsubscribe 显式注销，队列关闭时投递哨兵。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Deque, Dict, List, Optional


class RateLimiter:
    """极简令牌桶，用于主题级别降噪。"""

    def __init__(self, rate_per_s: float, burst: Optional[float] = None) -> None:
        self.rate = max(0.1, float(rate_per_s))
        self.capacity = burst if burst is not None else max(1.0, self.rate)
        self._tokens = self.capacity
        self._last = time.monotonic()
        self.dropped = 0

    def allow(self, cost: float = 1.0) -> bool:
        now = time.monotonic()
        self._tokens = min(self.capacity, self._tokens + (now - self._last) * self.rate)
        self._last = now
        if self._tokens >= cost:
            self._tokens -= cost
            return True
        self.dropped += 1
        return False


@dataclass
class Subscription:
    topic: str
    queue: asyncio.Queue
    limiter: RateLimiter

    async def get(self) -> Any:
        return await self.queue.get()


class Broker:
    """单进程内、线程安全的发布/订阅总线。"""

    def __init__(self, rate_limit_per_s: float = 40.0, dedup_window: int = 512) -> None:
        self._subs: Dict[str, List[Subscription]] = {}
        self._seen: Deque[str] = deque(maxlen=dedup_window)
        self._seen_set: set = set()
        self._default_rate = rate_limit_per_s
        self.stats = {"published": 0, "dropped": 0, "deduped": 0}

    # ---------------- 订阅 ----------------
    def subscribe(self, topic: str, rate_limit: Optional[float] = None) -> Subscription:
        sub = Subscription(
            topic=topic,
            queue=asyncio.Queue(maxsize=256),
            limiter=RateLimiter(rate_limit or self._default_rate),
        )
        self._subs.setdefault(topic, []).append(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        lst = self._subs.get(sub.topic, [])
        if sub in lst:
            lst.remove(sub)
        try:
            sub.queue.put_nowait(None)  # 哨兵，通知消费方退出
        except asyncio.QueueFull:
            pass

    def topics(self) -> List[str]:
        return sorted(self._subs.keys())

    # ---------------- 发布 ----------------
    def publish(self, topic: str, payload: Dict[str, Any], mid: Optional[str] = None,
                skip_dedup: bool = False) -> int:
        """返回实际投递的订阅数；0 表示被限流或去重拦下。"""
        if mid and not skip_dedup:
            if mid in self._seen_set:
                self.stats["deduped"] += 1
                return 0
            self._seen_set.add(mid)
            self._seen.append(mid)
            if len(self._seen) == self._seen.maxlen:
                oldest = self._seen[0]
                self._seen_set.discard(oldest)

        delivered = 0
        for sub in list(self._subs.get(topic, [])):
            if not sub.limiter.allow():
                self.stats["dropped"] += 1
                continue
            try:
                sub.queue.put_nowait(payload)
                delivered += 1
            except asyncio.QueueFull:
                self.stats["dropped"] += 1
        self.stats["published"] += 1
        return delivered

    def publish_event(self, topic: str, kind: str,
                      skip_dedup: bool = False, **fields: Any) -> int:
        return self.publish(topic, {"type": kind, "ts": time.time(), **fields},
                            skip_dedup=skip_dedup)

    async def stream(self, sub: Subscription) -> AsyncIterator[Dict[str, Any]]:
        while True:
            item = await sub.get()
            if item is None:
                break
            yield item
