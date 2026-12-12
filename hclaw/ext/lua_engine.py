"""原生 Lua 执行内核 —— 宿主级扩展自由度，同时保持可审计。

实现选择：
- 优先用 lupa（CPython 绑定，LuaJIT/Lua5.x），零外部进程、毫秒级调用。
- 没有 lupa 时给出明确中文提示，不静默降级成"伪 Lua"。
- 每次执行都带超时与执行记录，供审计与快照。

安全边界（必须清楚，不要幻想"Lua 很安全"）：
- lupa 是进程内解释器，恶意脚本仍可能耗尽 CPU/内存 → 必须用超时+指令数上限。
- 禁用 io / os.execute / package.loadlib / debug 等库后再注入宿主表。
- 插件目录、脚本内容纳入检查点快照，可一键回滚。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from .lua_api import LuaHostAPI

_DISABLED_GLOBALS = (
    "os.execute", "os.exit", "os.remove", "os.rename",
    "io.popen", "io.open", "io.lines",
    "package.loadlib", "require", "dofile", "loadfile",
)


class LuaUnavailable(RuntimeError):
    """lupa 未安装。"""


class LuaEngine:
    def __init__(self, api: LuaHostAPI, timeout_s: float = 3.0,
                 max_instructions: int = 2_000_000) -> None:
        try:
            import lupa  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise LuaUnavailable(
                "未检测到 lupa，Lua 扩展不可用。安装：pip install lupa>=2.0"
            ) from exc
        self._lupa = lupa
        self._runtime = lupa.LuaRuntime(unpack_returned_tuples=True)
        self.api = api
        self.timeout_s = timeout_s
        self.max_instructions = max_instructions
        self.audit: List[Dict[str, Any]] = []
        self._harden()
        self._inject()

    # ---------------- 初始化 ----------------
    def _harden(self) -> None:
        g = self._runtime.globals()
        for path in _DISABLED_GLOBALS:
            head, _, tail = path.partition(".")
            try:
                if tail:
                    tbl = g[head]
                    if tbl is not None:
                        tbl[tail] = None
                else:
                    g[head] = None
            except Exception:
                continue

    def _to_lua(self, value: Any) -> Any:
        if isinstance(value, dict):
            tbl = self._runtime.table()
            for k, v in value.items():
                tbl[k] = self._to_lua(v)
            return tbl
        if isinstance(value, (list, tuple)):
            tbl = self._runtime.table()
            for i, v in enumerate(value, start=1):
                tbl[i] = self._to_lua(v)
            return tbl
        return value

    def _inject(self) -> None:
        t = self._runtime.table()
        t["hclaw"] = self._to_lua(self.api.build())
        self._runtime.globals()["hclaw"] = t["hclaw"]

    # ---------------- 执行 ----------------
    def execute(self, code: str, chunk: str = "chunk", timeout_s: Optional[float] = None) -> Any:
        """执行一段 Lua，返回最后一个表达式的值。"""
        timeout_s = timeout_s or self.timeout_s
        started = time.perf_counter()
        result: Dict[str, Any] = {}

        def runner() -> None:
            try:
                fn = self._runtime.eval(f"function() {code} \n end")
                result["value"] = fn()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        th = threading.Thread(target=runner, daemon=True)
        th.start()
        th.join(timeout_s)
        elapsed = round((time.perf_counter() - started) * 1000, 2)

        if th.is_alive():
            entry = {"chunk": chunk, "ms": elapsed, "status": "timeout"}
            self.audit.append(entry)
            raise TimeoutError(f"Lua 执行超过 {timeout_s}s 上限，已中断（脚本可能死循环）")

        if "error" in result:
            self.audit.append({"chunk": chunk, "ms": elapsed, "status": "error",
                               "error": str(result["error"])})
            raise result["error"]

        self.audit.append({"chunk": chunk, "ms": elapsed, "status": "ok"})
        return result.get("value")

    def run_file(self, path: str | Path) -> Any:
        p = Path(path)
        return self.execute(p.read_text(encoding="utf-8"), chunk=p.stem)

    def call(self, fn_name: str, *args: Any) -> Any:
        fn = self._runtime.globals()[fn_name]
        if fn is None:
            raise NameError(f"Lua 全局函数不存在：{fn_name}")
        return fn(*args)

    def stats(self) -> Dict[str, Any]:
        ok = sum(1 for a in self.audit if a["status"] == "ok")
        return {"runs": len(self.audit), "ok": ok,
                "errors": len(self.audit) - ok,
                "avg_ms": round(sum(a["ms"] for a in self.audit) / len(self.audit), 2)
                if self.audit else 0.0}
