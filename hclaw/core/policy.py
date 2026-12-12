"""权限策略 —— 每个 Agent 一把锁，能力靠声明、不靠自觉。

策略来源：人格 DSL 里的 permissions 段 + 全局默认。
匹配采用 glob（fnmatch），例如 "fs.write:*"、"tool.shell.*"。
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from typing import Iterable, List, Optional, Sequence


class PolicyViolation(PermissionError):
    """越权访问。调度层必须捕获并回一条 ERROR 事件，不允许静默吞掉。"""


DEFAULT_PERMISSIONS: Sequence[str] = (
    "agent.chat",
    "fs.read:*",
    "tool.memory.*",
    "tool.skill.*",
    "ui.patch",
)

DEFAULT_DENY: Sequence[str] = (
    "tool.shell.dangerous",
    "fs.write:C:\\Windows",
    "net.raw",
)


@dataclass
class Policy:
    """单个 Agent 的权限视图。"""

    agent_id: str
    allow: List[str] = field(default_factory=lambda: list(DEFAULT_PERMISSIONS))
    deny: List[str] = field(default_factory=lambda: list(DEFAULT_DENY))
    max_subagents: int = 4
    max_turns: int = 60
    read_roots: List[str] = field(default_factory=list)

    # ---------------- 判定 ----------------
    def _match(self, patterns: Iterable[str], action: str) -> Optional[str]:
        for pat in patterns:
            if fnmatch.fnmatchcase(action, pat):
                return pat
        return None

    def check(self, action: str) -> None:
        """deny 优先于 allow —— 这是安全默认。"""
        denied = self._match(self.deny, action)
        if denied:
            raise PolicyViolation(f"{self.agent_id} 被禁止执行 {action}（命中 deny: {denied}）")
        if not self._match(self.allow, action):
            raise PolicyViolation(f"{self.agent_id} 未被授予 {action}")

    def can(self, action: str) -> bool:
        try:
            self.check(action)
            return True
        except PolicyViolation:
            return False

    def check_path(self, action: str, path: str) -> None:
        self.check(action)
        if self.read_roots:
            from pathlib import Path
            p = str(Path(path).resolve())
            if not any(fnmatch.fnmatch(p, r) or p.startswith(str(r).replace("*", "")) for r in self.read_roots):
                raise PolicyViolation(f"{path} 不在 {self.agent_id} 的授权根目录内")

    @classmethod
    def from_persona(cls, agent_id: str, permissions: Sequence[str] | None,
                     max_subagents: int = 4, max_turns: int = 60,
                     read_roots: Sequence[str] | None = None) -> "Policy":
        allow = list(permissions) if permissions else list(DEFAULT_PERMISSIONS)
        return cls(agent_id=agent_id, allow=allow, max_subagents=max_subagents,
                   max_turns=max_turns, read_roots=list(read_roots or []))
