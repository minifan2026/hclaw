"""会话状态机 —— 多 Agent 调度体系的地基。

状态迁移（唯一合法路径）：

    IDLE ──start──▶ RUNNING ──pause──▶ PAUSED ──resume──▶ RUNNING
      ▲                 │                                   │
      └──────idle───────┴──────────terminate─┬──────────────┘
                                            ▼
                                       TERMINATED（终态，不可复活）

任何越界迁移抛 SessionError，避免"静默报错"——这是原生实现最常掉的坑。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional


class SessionState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    TERMINATED = "terminated"


class SessionError(RuntimeError):
    """非法状态迁移 / 配额越界。"""


_LEGAL = {
    (SessionState.IDLE, SessionState.RUNNING),
    (SessionState.RUNNING, SessionState.PAUSED),
    (SessionState.IDLE, SessionState.PAUSED),      # 空闲态也允许挂起（人主动按暂停）
    (SessionState.PAUSED, SessionState.RUNNING),
    (SessionState.RUNNING, SessionState.IDLE),
    (SessionState.IDLE, SessionState.TERMINATED),
    (SessionState.RUNNING, SessionState.TERMINATED),
    (SessionState.PAUSED, SessionState.TERMINATED),
}


@dataclass
class Session:
    id: str
    persona: str = "alo"
    state: SessionState = SessionState.IDLE
    turn: int = 0
    created_at: float = field(default_factory=time.time)
    last_beat: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    children: List[str] = field(default_factory=list)
    meta: Dict[str, str] = field(default_factory=dict)
    terminate_reason: Optional[str] = None
    history: List[Dict] = field(default_factory=list)

    # ---------------- 状态机 ----------------
    def transition(self, to: SessionState, reason: str = "") -> None:
        if (self.state, to) not in _LEGAL:
            raise SessionError(
                f"会话 {self.id} 非法状态迁移：{self.state.value} -> {to.value}（{reason or '未提供原因'}）"
            )
        self.state = to
        self.last_active = time.time()
        if to is SessionState.TERMINATED:
            self.terminate_reason = reason or "user"

    def start(self) -> None:
        self.transition(SessionState.RUNNING, "start")

    def pause(self) -> None:
        self.transition(SessionState.PAUSED, "pause")

    def resume(self) -> None:
        self.transition(SessionState.RUNNING, "resume")

    def idle(self) -> None:
        self.transition(SessionState.IDLE, "idle")

    def terminate(self, reason: str = "user") -> None:
        if self.state is SessionState.TERMINATED:
            return
        self.transition(SessionState.TERMINATED, reason)

    # ---------------- 运行期 ----------------
    @property
    def alive(self) -> bool:
        return self.state in (SessionState.IDLE, SessionState.RUNNING, SessionState.PAUSED)

    def beat(self) -> None:
        self.last_beat = time.time()

    def count_turn(self, limit: int) -> None:
        self.turn += 1
        self.last_active = time.time()
        if self.turn > limit:
            self.terminate("quota")
            raise SessionError(f"会话 {self.id} 超出轮次配额 {limit}，已强制终止")

    def append(self, record: Dict) -> None:
        self.history.append(record)
        if len(self.history) > 200:
            del self.history[: len(self.history) - 200]

    def to_dict(self) -> Dict:
        return {
            "id": self.id,
            "persona": self.persona,
            "state": self.state.value,
            "turn": self.turn,
            "created_at": self.created_at,
            "last_beat": self.last_beat,
            "children": self.children,
            "meta": self.meta,
            "terminate_reason": self.terminate_reason,
            "history_size": len(self.history),
        }
