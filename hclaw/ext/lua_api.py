"""平台专属 Lua API —— 插件能干什么，全部由这里定义。

宿主暴露给 Lua 的表（hclaw.*）：
    hclaw.log(level, msg)                      日志
    hclaw.version                              版本号（只读）
    hclaw.fs.read(path) -> string             受策略约束
    hclaw.fs.write(path, data) -> bool        受策略约束
    hclaw.fs.list(dir) -> table
    hclaw.memory.write(text, table?) -> id
    hclaw.memory.search(q, k) -> table
    hclaw.tool.call(name, table) -> table     转调调度层工具
    hclaw.ui.patch(html, table?) -> bool      改写动态界面（运行时生效）
    hclaw.agent.spawn(role, task) -> id       派生一次性子 Agent
    hclaw.json.encode / decode

安全原则：
- 每个调用都过 Policy，权限不够直接抛错，异常文案为中文。
- 文件访问强制落在 workspace 根内，路径穿越（..）直接拒绝。
- 无 os.execute / io.popen 暴露；由 LuaEngine 在加载脚本时禁用危险库。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional

log = logging.getLogger("hclaw.lua")


class LuaPermissionError(PermissionError):
    pass


class LuaHostAPI:
    def __init__(
        self,
        workspace: Path,
        policy: Any = None,
        memory: Any = None,
        tools: Optional[Dict[str, Callable[..., Any]]] = None,
        ui_patch: Optional[Callable[[str, Dict[str, Any]], bool]] = None,
        spawn: Optional[Callable[[str, str], str]] = None,
        version: str = "0.1.0",
    ) -> None:
        self.workspace = Path(workspace).resolve()
        self.policy = policy
        self.memory = memory
        self.tools = tools or {}
        self._ui_patch = ui_patch
        self._spawn = spawn
        self.version = version
        self.calls: list = []

    # ---------------- 内部 ----------------
    def _record(self, fn: str, args: Any) -> None:
        self.calls.append({"fn": fn, "args": repr(args)[:200]})

    def _check(self, action: str) -> None:
        if self.policy is None:
            return
        self.policy.check(action)

    def _safe_path(self, raw: str) -> Path:
        p = (self.workspace / str(raw)).resolve() if not Path(str(raw)).is_absolute() else Path(str(raw)).resolve()
        if p != self.workspace and self.workspace not in p.parents:
            raise LuaPermissionError(f"路径越界，拒绝访问：{raw}")
        return p

    # ---------------- 暴露给 Lua 的绑定 ----------------
    def build(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "log": self.log,
            "fs": {"read": self.fs_read, "write": self.fs_write, "list": self.fs_list},
            "memory": {"write": self.memory_write, "search": self.memory_search},
            "tool": {"call": self.tool_call},
            "ui": {"patch": self.ui_patch},
            "agent": {"spawn": self.agent_spawn},
            "json": {"encode": self.json_encode, "decode": self.json_decode},
        }

    # ---------------- 实现 ----------------
    def log(self, level: str = "info", msg: str = "") -> None:
        self._record("log", (level, msg))
        getattr(log, str(level).lower(), log.info)("[lua] %s", msg)

    def fs_read(self, path: str) -> str:
        self._record("fs.read", path)
        self._check(f"fs.read:{path}")
        p = self._safe_path(path)
        return p.read_text(encoding="utf-8")

    def fs_write(self, path: str, data: str) -> bool:
        self._record("fs.write", path)
        self._check(f"fs.write:{path}")
        p = self._safe_path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(data), encoding="utf-8")
        return True

    def fs_list(self, path: str = ".") -> list:
        self._record("fs.list", path)
        self._check(f"fs.read:{path}")
        p = self._safe_path(path)
        if not p.exists():
            return []
        return sorted(x.name for x in p.iterdir())

    def memory_write(self, text: str, meta: Optional[Dict[str, Any]] = None) -> str:
        self._record("memory.write", text)
        self._check("tool.memory.write")
        if not self.memory:
            raise RuntimeError("记忆模块未接入")
        meta = meta or {}
        item = self.memory.remember(
            text, namespace=str(meta.get("namespace", "lua")),
            tags=meta.get("tags") or [], importance=float(meta.get("importance", 0.5)),
            source="lua",
        )
        return item.id

    def memory_search(self, query: str, k: int = 5) -> list:
        self._record("memory.search", query)
        self._check("tool.memory.read")
        if not self.memory:
            return []
        return [i.text for i in self.memory.recall(query, int(k))]

    def tool_call(self, name: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._record("tool.call", name)
        try:
            self._check(f"tool.{name}")
        except Exception as exc:  # 权限拒绝走错误通道，脚本不至于整段崩掉
            return {"ok": False, "error": f"权限拒绝：{exc}"}
        fn = self.tools.get(name)
        if fn is None:
            return {"ok": False, "error": f"未注册的工具：{name}"}
        try:
            return {"ok": True, "result": fn(**(args or {}))}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    def ui_patch(self, html: str, meta: Optional[Dict[str, Any]] = None) -> bool:
        self._record("ui.patch", len(html))
        self._check("ui.patch")
        if not self._ui_patch:
            return False
        return bool(self._ui_patch(str(html), dict(meta or {})))

    def agent_spawn(self, role: str, task: str) -> str:
        self._record("agent.spawn", role)
        self._check("agent.spawn")
        if not self._spawn:
            raise RuntimeError("调度层未接入子 Agent 派生")
        return str(self._spawn(str(role), str(task)))

    def json_encode(self, value: Any) -> str:
        return json.dumps(value, ensure_ascii=False)

    def json_decode(self, text: str) -> Any:
        return json.loads(text)
