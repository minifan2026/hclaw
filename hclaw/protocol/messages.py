"""统一消息协议（Runtime Adapter 层的交换格式）。

设计约束：
1. 只依赖标准库，可被任意 Runtime 后端解析（Hermes 适配器、内置 Local Runtime）。
2. 信封（Envelope）与内容（Message）分离：信封管路由，内容管语义。
3. 所有字段可 JSON 序列化，禁止携带不可序列化对象。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Dict, Optional


class Role(str, Enum):
    """消息发出方角色。"""

    USER = "user"
    AGENT = "agent"
    SYSTEM = "system"
    TOOL = "tool"


class Kind(str, Enum):
    """消息语义类型。"""

    TEXT = "text"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    EVENT = "event"
    ERROR = "error"


def new_id(prefix: str = "m") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class Message:
    """语义内容。"""

    role: Role
    kind: Kind = Kind.TEXT
    content: str = ""
    agent_id: Optional[str] = None
    tool_name: Optional[str] = None
    data: Dict[str, Any] = field(default_factory=dict)

    def fingerprint(self) -> str:
        """用于死循环检测的内容指纹（忽略时间与 id）。"""
        raw = json.dumps(
            {"r": self.role.value, "k": self.kind.value, "c": self.content,
             "t": self.tool_name, "d": self.data},
            ensure_ascii=False, sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["role"] = self.role.value
        d["kind"] = self.kind.value
        return d


@dataclass
class Envelope:
    """路由信封。"""

    session_id: str
    message: Message
    sender: str = "user"
    target: Optional[str] = None
    parent_id: Optional[str] = None
    depth: int = 0
    trace: list = field(default_factory=list)
    id: str = field(default_factory=lambda: new_id("env"))
    ts: float = field(default_factory=time.time)

    def child(self, sender: str, target: Optional[str]) -> "Envelope":
        """派生一条子消息（深度 +1，用于配额与熔断判定）。"""
        return Envelope(
            session_id=self.session_id,
            message=self.message,
            sender=sender,
            target=target,
            parent_id=self.id,
            depth=self.depth + 1,
            trace=self.trace + [self.id],
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "sender": self.sender,
            "target": self.target,
            "parent_id": self.parent_id,
            "depth": self.depth,
            "ts": self.ts,
            "trace": self.trace,
            "message": self.message.to_dict(),
        }


# --------------------------------------------------------------------------
# 私有会话终止协议：消息正文中出现 !<session_id>! 即视为终止本轮对话。
# --------------------------------------------------------------------------
TERMINATE_PATTERN = re.compile(r"!(?P<sid>[A-Za-z0-9_\-]{3,64})!")


def parse_terminate(text: str) -> Optional[str]:
    """从任意文本中抽取终止指令携带的 session_id。"""
    if not text:
        return None
    m = TERMINATE_PATTERN.search(text)
    return m.group("sid") if m else None
