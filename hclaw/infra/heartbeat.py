"""心跳服务 —— 探测会话是否还活着。

原生实现里子 Agent 一挂就整条链路静默；这里用固定节拍的守护协程把
"心跳超时"变成一条可观测事件，交给调度层决定暂停还是终止。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from .session import Session, SessionState


@dataclass
class HeartbeatEvent:
    session_id: str
    kind: str          # beat | timeout | recovered
    at: float
    idle_s: float = 0.0


class HeartbeatService:
    def __init__(
        self,
        interval: float = 5.0,
        timeout: float = 30.0,
        on_event: Optional[Callable[[HeartbeatEvent], None]] = None,
        on_timeout: Optional[Callable[[Session], None]] = None,
    ) -> None:
        self.interval = max(0.5, float(interval))
        self.timeout = max(self.interval, float(timeout))
        self.on_event = on_event
        self.on_timeout = on_timeout
        self._task: Optional[asyncio.Task] = None
        self._sessions: Dict[str, Session] = {}
        self.running = False
        self.timeouts = 0

    def register(self, session: Session) -> None:
        self._sessions[session.id] = session

    def unregister(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def tracked(self) -> List[str]:
        return list(self._sessions)

    async def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._loop(), name="hclaw-heartbeat")

    async def stop(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _loop(self) -> None:
        while self.running:
            self.tick()
            await asyncio.sleep(self.interval)

    def tick(self, now: Optional[float] = None) -> List[HeartbeatEvent]:
        """一次扫描。同步方法，方便单测直接驱动。"""
        now = now if now is not None else time.time()
        events: List[HeartbeatEvent] = []
        for sess in list(self._sessions.values()):
            if sess.state in (SessionState.PAUSED, SessionState.TERMINATED):
                continue
            idle = now - max(sess.last_beat, sess.last_active)
            ev = HeartbeatEvent(sess.id, "beat", now, idle)
            if idle > self.timeout:
                ev.kind = "timeout"
                self.timeouts += 1
                if self.on_timeout:
                    self.on_timeout(sess)
            events.append(ev)
            if self.on_event:
                self.on_event(ev)
        return events
