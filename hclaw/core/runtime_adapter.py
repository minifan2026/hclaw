"""Runtime 适配层 —— 统一消息协议 ↔ 具体 Runtime 后端。

约定（RuntimeAdapter 协议）：
    name                      后端名
    available() -> bool       本机是否具备该后端
    async think(env) -> Reply 单步推理，返回统一消息
    async cancel(session_id)  尽力终止

内置后端：
    LocalEchoRuntime  零依赖、确定性，用于冷启动/离线/老旧机型/单元测试
    HermesCliRuntime  适配外部 Hermes 工作流进程（stdio 行协议 JSON）

新增后端只需实现同名三个方法，调度层无需改动。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, runtime_checkable

from ..protocol.messages import Envelope, Kind, Message, Role


@dataclass
class Reply:
    """Runtime 单步产出。"""

    content: str
    kind: Kind = Kind.TEXT
    data: Dict[str, Any] = field(default_factory=dict)
    spawn: list = field(default_factory=list)   # [{"role": "...", "task": "..."}]
    done: bool = True

    def to_message(self, agent_id: str) -> Message:
        return Message(role=Role.AGENT, kind=self.kind, content=self.content,
                       agent_id=agent_id, data=dict(self.data))


@runtime_checkable
class RuntimeAdapter(Protocol):
    name: str

    def available(self) -> bool: ...
    async def think(self, env: Envelope) -> Reply: ...
    async def cancel(self, session_id: str) -> None: ...


# --------------------------------------------------------------------------
# 内置本地后端
# --------------------------------------------------------------------------
class LocalEchoRuntime:
    """零依赖确定性后端：人格化应答 + 可解析的技能意图。

    它不是玩具：没有模型 API 时的降级路径、CI 里的回归基线、以及
    "无 AVX 老机器" 上唯一保证能跑的后端。
    """

    name = "local"

    def __init__(self, persona: str = "阿罗", lua: Any = None) -> None:
        self.persona = persona
        self.lua = lua
        self.cancelled: set = set()

    def available(self) -> bool:
        return True

    async def think(self, env: Envelope) -> Reply:
        if env.session_id in self.cancelled:
            return Reply(content="本轮对话已按终止协议停止。", done=True)

        text = env.message.content.strip()
        lower = text.lower()

        if text.startswith("/lua "):
            return Reply(content=self._run_lua(text[5:]), kind=Kind.TEXT)

        if lower in ("ping", "心跳"):
            return Reply(content="pong", data={"echo": True})

        if text.startswith("/skill "):
            return Reply(
                content=f"已接收技能调用请求：{text[7:]}",
                kind=Kind.TOOL_CALL,
                data={"skill": text[7:].strip(), "status": "queued"},
            )

        head = text[:24]
        return Reply(
            content=f"[{self.persona}] 收到：「{head}{'…' if len(text) > 24 else ''}」",
            data={"persona": self.persona, "lang": "zh", "runtime": self.name},
        )

    def _run_lua(self, code: str) -> str:
        if not self.lua:
            return "Lua 引擎未启用（安装 lupa 或开启 lua_enabled 后可用）。"
        try:
            return str(self.lua.execute(code))
        except Exception as exc:  # noqa: BLE001
            return f"Lua 执行失败：{exc}"

    async def cancel(self, session_id: str) -> None:
        self.cancelled.add(session_id)


# --------------------------------------------------------------------------
# Hermes 工作流适配器
# --------------------------------------------------------------------------
class HermesCliRuntime:
    """把外部 Hermes 进程接到统一协议上。

    协议：stdio，一行一条 JSON。
        写：{"id": "...", "session": "...", "role": "user", "content": "..."}
        读：{"id": "...", "role": "agent", "content": "...", "done": true}
    """

    name = "hermes"

    def __init__(self, command: Optional[str] = None, exe: Optional[str] = None) -> None:
        self.command = command or os.environ.get(
            "HCLAW_HERMES_CMD", "python -m hermes.runtime --stdio")
        self.exe = exe or shutil.which("hermes")
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._lock = asyncio.Lock()

    def available(self) -> bool:
        return bool(self.exe) or bool(os.environ.get("HCLAW_HERMES_CMD"))

    async def _ensure(self) -> asyncio.subprocess.Process:
        if self._proc and self._proc.returncode is None:
            return self._proc
        self._proc = await asyncio.create_subprocess_exec(
            *self.command.split(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return self._proc

    async def think(self, env: Envelope) -> Reply:
        proc = await self._ensure()
        payload = {
            "id": env.id,
            "session": env.session_id,
            "role": env.message.role.value,
            "content": env.message.content,
            "meta": env.message.data,
        }
        async with self._lock:
            assert proc.stdin and proc.stdout
            proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            await proc.stdin.drain()
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=120)
        if not line:
            raise RuntimeError("Hermes 后端无响应（进程可能已退出）")
        raw = json.loads(line.decode("utf-8", "replace"))
        return Reply(
            content=str(raw.get("content", "")),
            kind=Kind(raw.get("kind", "text")),
            data=dict(raw.get("meta", {})),
            done=bool(raw.get("done", True)),
            spawn=list(raw.get("spawn", [])),
        )

    async def cancel(self, session_id: str) -> None:
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
            except ProcessLookupError:
                pass


# --------------------------------------------------------------------------
def get_runtime(kind: str = "local", **kwargs: Any) -> RuntimeAdapter:
    if kind == "hermes":
        return HermesCliRuntime(**kwargs)
    return LocalEchoRuntime(**kwargs)
