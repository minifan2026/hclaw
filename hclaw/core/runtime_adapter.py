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
import urllib.error
import urllib.request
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

        head = text[:60]
        return Reply(
            content=(
                "**本地回显模式** · 当前没有连上模型后端，这条回复由内核直接生成，"
                "不具备智能。\n\n"
                f"我收到了：{head}{'…' if len(text) > 60 else ''}\n\n"
                "在「设置」里把后端切到 Ollama，或先 `ollama serve` 并拉一个模型，"
                "之后就是真模型在答。"
            ),
            data={"persona": self.persona, "lang": "zh", "runtime": self.name, "echo": True},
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
# 本地大模型后端（Ollama）
# --------------------------------------------------------------------------
class OllamaRuntime:
    """接本机 Ollama：零 API Key、全离线、模型可换。

    协议：POST /api/chat（stream=false），GET /api/tags 探活。
    上下文策略：Runtime 自己维护每会话滚动窗口（默认 8 条），
    调度层保持无状态；窗口超长先丢最早的一问一答。
    """

    name = "ollama"
    loop_capable = True   # 支持 Agent 循环的单步补全（complete()）

    def __init__(
        self,
        model: str = "qwen2.5:7b-instruct",
        base_url: str = "http://127.0.0.1:11434",
        system_prompt: str = "",
        timeout_s: float = 120.0,
        temperature: float = 0.7,
        history_turns: int = 4,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.system_prompt = system_prompt or "你是 hclaw 的桌面助手，用简体中文回答，结论先行。"
        self.timeout_s = max(10.0, float(timeout_s))
        self.temperature = temperature
        self.history_turns = max(0, int(history_turns))
        self._history: Dict[str, list] = {}
        self.cancelled: set = set()

    # ---------------- 探活 ----------------
    def _get(self, path: str, timeout: float = 5.0) -> Dict[str, Any]:
        req = urllib.request.Request(self.base_url + path, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def available(self) -> bool:
        try:
            self._get("/api/tags", timeout=3.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    def models(self) -> list:
        try:
            return [m.get("name", "") for m in self._get("/api/tags").get("models", [])]
        except Exception:  # noqa: BLE001
            return []

    def has_model(self) -> bool:
        names = self.models()
        return any(self.model == n or self.model in n for n in names)

    # ---------------- 推理 ----------------
    def _post_chat(self, messages: list) -> Dict[str, Any]:
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "options": {"temperature": self.temperature},
        }
        req = urllib.request.Request(
            self.base_url + "/api/chat",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"Ollama 返回 {exc.code}：{detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"连不上 Ollama（{self.base_url}）：{exc.reason}。"
                "请确认 ollama serve 已运行，或 ollama pull 该模型。"
            ) from exc
        except TimeoutError as exc:
            raise RuntimeError(f"Ollama 推理超时（>{self.timeout_s:.0f}s），可换更小模型。") from exc

    async def complete(self, messages: list) -> str:
        """单步补全：给 Agent 循环用（调用方自己拼 messages，不写 history）。"""
        raw = await asyncio.to_thread(self._post_chat, messages)
        return str((raw.get("message") or {}).get("content", "")).strip()

    async def think(self, env: Envelope) -> Reply:
        if env.session_id in self.cancelled:
            return Reply(content="本轮对话已按终止协议停止。")

        hist = self._history.setdefault(env.session_id, [])
        messages = [{"role": "system", "content": self.system_prompt}]
        messages += hist[-(self.history_turns * 2):] if self.history_turns else []
        messages.append({"role": "user", "content": env.message.content})

        raw = await asyncio.to_thread(self._post_chat, messages)
        content = str((raw.get("message") or {}).get("content", "")).strip()
        usage = {
            "model": raw.get("model", self.model),
            "eval_count": raw.get("eval_count"),
            "total_duration_ms": round((raw.get("total_duration") or 0) / 1e6, 1),
        }

        if self.history_turns:
            hist.append({"role": "user", "content": env.message.content})
            hist.append({"role": "assistant", "content": content})
            del hist[: max(0, len(hist) - self.history_turns * 2)]

        return Reply(content=content or "（模型返回空内容）", data=usage)

    def history_messages(self, session_id: str) -> list:
        """给 Agent 循环取滚动上下文（只读副本）。"""
        return [dict(m) for m in self._history.get(session_id, [])]

    def remember_turn(self, session_id: str, user_text: str, answer: str) -> None:
        """循环结束后由调度层回写一轮，保持多轮上下文。"""
        if not self.history_turns:
            return
        hist = self._history.setdefault(session_id, [])
        hist.append({"role": "user", "content": user_text})
        hist.append({"role": "assistant", "content": answer})
        del hist[: max(0, len(hist) - self.history_turns * 2)]

    async def cancel(self, session_id: str) -> None:
        """Ollama 无单请求取消接口；标记后该会话后续请求直接短路。"""
        self.cancelled.add(session_id)
        self._history.pop(session_id, None)


# --------------------------------------------------------------------------
def get_runtime(kind: str = "local", **kwargs: Any) -> RuntimeAdapter:
    if kind == "hermes":
        return HermesCliRuntime(**kwargs)
    if kind == "ollama":
        return OllamaRuntime(**kwargs)
    return LocalEchoRuntime(**kwargs)

