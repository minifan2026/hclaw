"""熔断器 —— 专治多 Agent 死循环、错误风暴、预算失控。

四道闸：
1. 环路闸：同一内容指纹在同一会话里重复出现超过 N 次 → 熔断。
2. 深度闸：Envelope.depth 超过上限 → 拒绝派生。
3. 子 Agent 闸：单会话并发子 Agent 数超过配额 → 拒绝。
4. 错误风暴闸：连续 ERROR 达到阈值 → 打开熔断，冷却后半开试探。
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Deque, Dict, Optional


class Decision(str, Enum):
    ALLOW = "allow"
    BLOCK_LOOP = "block_loop"
    BLOCK_DEPTH = "block_depth"
    BLOCK_QUOTA = "block_quota"
    BLOCK_OPEN = "block_open"


@dataclass
class BreakerState:
    open: bool = False
    opened_at: float = 0.0
    error_streak: int = 0
    trips: int = 0


class CircuitBreaker:
    def __init__(self, max_loop: int = 3, max_depth: int = 3,
                 max_children: int = 4, error_streak_limit: int = 5,
                 cooldown_s: float = 30.0, window_s: float = 120.0) -> None:
        self.max_loop = max_loop
        self.max_depth = max_depth
        self.max_children = max_children
        self.error_streak_limit = error_streak_limit
        self.cooldown = cooldown_s
        self.window = window_s
        self._fp: Dict[str, Deque[float]] = defaultdict(deque)
        self._children: Dict[str, int] = defaultdict(int)
        self._st: Dict[str, BreakerState] = defaultdict(BreakerState)
        self.audit: list = []

    # ---------------- 状态 ----------------
    def state(self, session_id: str) -> BreakerState:
        st = self._st[session_id]
        if st.open and time.time() - st.opened_at > self.cooldown:
            st.open = False       # 半开：放一条过去，出错就再开
            st.error_streak = 0
        return st

    def _trip(self, session_id: str, reason: str, decision: Decision) -> Decision:
        st = self._st[session_id]
        st.open = True
        st.opened_at = time.time()
        st.trips += 1
        self.audit.append({"ts": time.time(), "session": session_id,
                           "reason": reason, "trips": st.trips})
        return decision

    # ---------------- 闸门 ----------------
    def check(self, session_id: str, depth: int, fingerprint: str,
              spawning: bool = False) -> Decision:
        st = self.state(session_id)
        if st.open:
            return Decision.BLOCK_OPEN
        if depth > self.max_depth:
            return Decision.BLOCK_DEPTH
        if spawning and self._children[session_id] >= self.max_children:
            return Decision.BLOCK_QUOTA

        now = time.time()
        dq = self._fp[f"{session_id}:{fingerprint}"]
        while dq and now - dq[0] > self.window:
            dq.popleft()
        dq.append(now)
        if len(dq) > self.max_loop:
            return self._trip(session_id, f"内容指纹重复 {len(dq)} 次", Decision.BLOCK_LOOP)
        return Decision.ALLOW

    # ---------------- 记账 ----------------
    def register_child(self, session_id: str, delta: int = 1) -> None:
        self._children[session_id] += delta
        if self._children[session_id] < 0:
            self._children[session_id] = 0

    def record_error(self, session_id: str) -> None:
        st = self.state(session_id)
        st.error_streak += 1
        if st.error_streak >= self.error_streak_limit:
            self._trip(session_id, f"连续错误 {st.error_streak} 次", Decision.BLOCK_OPEN)

    def record_ok(self, session_id: str) -> None:
        self.state(session_id).error_streak = 0

    def reset(self, session_id: str) -> None:
        self._st[session_id] = BreakerState()
        self._children[session_id] = 0
        for k in [k for k in self._fp if k.startswith(f"{session_id}:")]:
            del self._fp[k]
