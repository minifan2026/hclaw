"""装配层 —— 把五个层拼成一个能跑起来的进程。

启动顺序（顺序不能乱，每步都有依赖）：
    1. 配置装载（网络模式校验必须最先做，宁可起不来也不能裸奔）
    2. 记忆库 → 3. Lua 宿主 API → 4. 插件扫描
    5. 调度核心（注入 runtime / lua / memory / plugins）
    6. 心跳服务（挂在独立事件循环线程）
    7. 检查点存储（把上面所有人的状态纳入快照源）
    8. 控制台 HTTP 服务 + WebView
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .config import Config, apply_utf8_console
from .core.orchestrator import Orchestrator
from .core.policy import Policy
from .core.runtime_adapter import LocalEchoRuntime, get_runtime
from .ext.lua_api import LuaHostAPI
from .ext.lua_engine import LuaEngine, LuaUnavailable
from .ext.memory_backends import MemoryService
from .ext.plugins import PluginLoader
from .ext.voice import VoiceEngine
from .infra.checkpoint import CheckpointStore
from .infra.heartbeat import HeartbeatService
from .persona.dsl import Persona, load_builtin
from .ui.server import ConsoleServer

log = logging.getLogger("hclaw.app")


class HclawApp:
    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or Config.load()
        self.config.network.validate()
        self.persona: Persona = load_builtin(self.config.persona)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None

        # ---- 扩展层 ----
        self.memory = MemoryService(self.config.memory_backend, self.config.memory_path)
        self.voice = VoiceEngine.auto(self.config.voice_enabled)
        self.lua: Any = None
        self.lua_api = LuaHostAPI(
            workspace=self.config.workspace_dir,
            policy=Policy(agent_id="lua", allow=["fs.read:*", "fs.write:*", "tool.memory.*", "ui.patch"]),
            memory=self.memory,
            version=__version__,
            ui_patch=self._ui_patch_hook,
            spawn=self._spawn_hook,
        )
        if self.config.lua_enabled:
            try:
                self.lua = LuaEngine(self.lua_api)
            except LuaUnavailable as exc:
                log.warning("Lua 扩展不可用：%s", exc)

        self.plugins = PluginLoader(self.config.data_dir / "plugins", lua=self.lua)
        self.plugins.scan()

        # ---- 核心层 ----
        runtime = self._build_runtime()
        self.orch = Orchestrator(config=self.config, runtime=runtime, lua=self.lua, memory=self.memory)
        self.orch.policies[self.persona.id] = Policy.from_persona(
            self.persona.id, self.persona.permissions,
            max_subagents=self.persona.max_subagents, max_turns=self.persona.max_turns,
            read_roots=self.persona.read_roots,
        )

        # ---- 基础设施层 ----
        self.heartbeat = HeartbeatService(
            interval=self.config.quota.heartbeat_interval_s,
            timeout=self.config.quota.heartbeat_timeout_s,
            on_event=self._on_beat,
            on_timeout=self._on_timeout,
        )
        self.orch.heartbeat = self.heartbeat

        self.checkpoint = CheckpointStore(
            self.config.snapshot_dir,
            sources={
                "state": self.config.state_dir,
                "memory.jsonl": self.config.memory_path,
                "ui-overrides": self.config.ui_override_dir,
            },
        )
        self.plugins.checkpoint = self.checkpoint

        self.console: Optional[ConsoleServer] = None
        self._stop = threading.Event()
        self._ui_patch_hook_enabled = True

    # ------------------------------------------------------------------
    # 事件钩子
    # ------------------------------------------------------------------
    def _build_runtime(self):
        cfg = self.config
        if cfg.runtime in ("auto", "ollama"):
            rt = get_runtime(
                "ollama",
                model=cfg.llm_model,
                base_url=cfg.llm_base_url,
                system_prompt=self.persona.system_prompt,
                timeout_s=cfg.llm_timeout_s,
                temperature=cfg.llm_temperature,
            )
            if not rt.available():
                if cfg.runtime == "ollama":
                    log.warning("Ollama 不可达（%s），降级为内置 Local 后端", cfg.llm_base_url)
                return LocalEchoRuntime(lua=self.lua, persona=self.persona.name)
            if not rt.has_model():
                log.warning("Ollama 未找到模型 %s（现有：%s），降级为内置 Local 后端",
                            cfg.llm_model, "、".join(rt.models()) or "无")
                return LocalEchoRuntime(lua=self.lua, persona=self.persona.name)
            log.info("Runtime：Ollama / %s @ %s", cfg.llm_model, cfg.llm_base_url)
            return rt
        if cfg.runtime == "hermes":
            rt = get_runtime("hermes")
            if rt.available():
                log.info("Runtime：Hermes 外部进程")
                return rt
            log.warning("Hermes 后端不可用（未找到命令 / HCLAW_HERMES_CMD），降级 Local")
        return LocalEchoRuntime(lua=self.lua, persona=self.persona.name)

    def _on_beat(self, ev: Any) -> None:
        if getattr(ev, "kind", "") == "timeout":
            log.warning("会话心跳超时：%s（空闲 %.1fs）", ev.session_id, ev.idle_s)

    def _on_timeout(self, session: Any) -> None:
        """超时不等于杀会话：先暂停，留给人判断，避免"静默报错"。"""
        from .infra.session import SessionState
        if session.state is SessionState.RUNNING:
            session.pause()

    def _ui_patch_hook(self, html: str, meta: dict) -> bool:
        if not self.console:
            return False
        self.console.ui_state.patch(html, meta)
        self.orch._emit(self.persona.id, "ui.patch", html=html)
        return True

    def _spawn_hook(self, role: str, task: str) -> str:
        """Lua 侧派生请求：只登记意图，真实派生统一走调度层配额。"""
        log.info("Lua 请求派生子 Agent：role=%s task=%s", role, task[:60])
        return "pending_dispatch"

    # ------------------------------------------------------------------
    # 设置（控制台“设置”页的唯一写入口）
    # ------------------------------------------------------------------
    SETTING_KEYS = ("theme", "memory_backend", "runtime", "llm_model",
                    "llm_base_url", "llm_temperature", "llm_timeout_s", "log_level")

    def settings_payload(self) -> dict:
        cfg = self.config
        return {
            "version": __version__,
            "theme": cfg.theme,
            "memory_backend": cfg.memory_backend,
            "memory_backends": ["qwenpaw", "simple", "off"],
            "runtime": cfg.runtime,
            "runtime_actual": self.orch.runtime.name,
            "runtimes": ["auto", "local", "ollama", "hermes"],
            "llm_model": cfg.llm_model,
            "llm_base_url": cfg.llm_base_url,
            "llm_temperature": cfg.llm_temperature,
            "llm_timeout_s": cfg.llm_timeout_s,
            "persona": cfg.persona,
            "quota": {
                "max_subagents_per_session": cfg.quota.max_subagents_per_session,
                "max_depth": cfg.quota.max_depth,
                "max_turns_per_session": cfg.quota.max_turns_per_session,
                "heartbeat_interval_s": cfg.quota.heartbeat_interval_s,
                "heartbeat_timeout_s": cfg.quota.heartbeat_timeout_s,
            },
            "network": {"host": cfg.network.host, "port": cfg.network.port,
                        "allow_lan": cfg.network.allow_lan, "token": cfg.network.token},
            "paths": {"data": str(cfg.data_dir), "memory": str(cfg.memory_path),
                      "workspace": str(cfg.workspace_dir)},
        }

    def apply_settings(self, patch: dict) -> dict:
        """改配置 → 落盘 → 就地生效。返回 {applied, notes}。"""
        cfg = self.config
        applied = {}
        notes = []

        for key in self.SETTING_KEYS:
            if key in patch and patch[key] is not None and patch[key] != "":
                value = patch[key]
                if key in ("llm_temperature", "llm_timeout_s"):
                    value = float(value)
                setattr(cfg, key, value)
                applied[key] = value

        if "quota" in patch and isinstance(patch["quota"], dict):
            for k, v in patch["quota"].items():
                if hasattr(cfg.quota, k) and v is not None:
                    setattr(cfg.quota, k, int(v) if str(v).isdigit() else v)
                    applied.setdefault("quota", {})[k] = getattr(cfg.quota, k)
            q = cfg.quota
            self.orch.quota = q
            self.orch.breaker.max_children = q.max_subagents_per_session
            self.orch.breaker.max_depth = q.max_depth
            self.orch.breaker.max_loop = q.max_loop_repeats
            self.heartbeat.interval = max(0.5, float(q.heartbeat_interval_s))
            self.heartbeat.timeout = max(self.heartbeat.interval, float(q.heartbeat_timeout_s))

        if any(k in applied for k in ("runtime", "llm_model", "llm_base_url",
                                      "llm_temperature", "llm_timeout_s")):
            old = self.orch.runtime.name
            self.orch.runtime = self._build_runtime()
            applied["runtime_actual"] = self.orch.runtime.name
            if self.orch.runtime.name != cfg.runtime:
                notes.append(f"请求后端 {cfg.runtime} 不可用，已回落 {self.orch.runtime.name}")
            elif old != self.orch.runtime.name:
                notes.append(f"后端已切换：{old} → {self.orch.runtime.name}")

        if "memory_backend" in applied:
            try:
                self.memory.switch(applied["memory_backend"])
                notes.append(f"记忆后端已切换：{applied['memory_backend']}")
            except ValueError as exc:
                notes.append(str(exc))

        if "theme" in applied:
            notes.append(f"主题：{applied['theme']}（界面即时应用）")

        cfg.save()
        self.orch._emit(self.persona.id, "settings.updated", applied=applied)
        return {"ok": True, "applied": applied, "notes": notes,
                "settings": self.settings_payload()}

    def models(self) -> dict:
        """模型清单：仅在 ollama 可达时给真实列表。"""
        from .core.runtime_adapter import OllamaRuntime
        rt = OllamaRuntime(model=self.config.llm_model, base_url=self.config.llm_base_url)
        ok = rt.available()
        names = rt.models() if ok else []
        return {"ok": True, "reachable": ok, "base_url": self.config.llm_base_url,
                "models": names, "current": self.config.llm_model}

    # ------------------------------------------------------------------
    # 运行
    # ------------------------------------------------------------------
    def start_loop(self) -> asyncio.AbstractEventLoop:
        if self._loop and self._loop.is_running():
            return self._loop
        self._loop = asyncio.new_event_loop()

        def runner() -> None:
            asyncio.set_event_loop(self._loop)
            self._loop.run_until_complete(self.heartbeat.start())
            self._loop.run_forever()

        self._loop_thread = threading.Thread(target=runner, name="hclaw-loop", daemon=True)
        self._loop_thread.start()
        return self._loop

    def serve(self, block: bool = True, open_ui: bool = True) -> str:
        self.start_loop()
        self.console = ConsoleServer(self.orch, self.config, plugins=self.plugins,
                                     checkpoint=self.checkpoint, memory=self.memory,
                                     app=self)
        self.console.loop = self._loop
        self.console.on_shutdown = self.request_stop
        url = self.console.start()
        log.info("控制台入口：%s/?token=%s", url, self.config.network.token)
        log.info("关闭方式：Ctrl+C，或控制台右上角「退出服务」")

        greeting = self.persona.greeting or "我在。"
        log.info("%s（runtime=%s, lua=%s, 技能=%d）", greeting,
                 self.orch.runtime.name, "on" if self.lua else "off",
                 len(self.orch.registry.skills.skills))

        if open_ui:
            from .ui.webview import launch
            mode = launch(url, block=False, on_close=self.request_stop)
            log.info("界面载体：%s；如窗口未自动打开，请手动访问 %s", mode, url)

        if block:
            # 关键：进程必须守着 HTTP 服务。
            # 之前这里是"开浏览器就返回"，进程退出后浏览器必然 ERR_CONNECTION_REFUSED。
            try:
                while not self._stop.wait(0.5):
                    pass
            except KeyboardInterrupt:
                log.info("收到 Ctrl+C，准备退出")
        return url

    def request_stop(self) -> None:
        """请求退出（控制台 /api/shutdown、窗口关闭、Ctrl+C 共用）。"""
        self._stop.set()

    def shutdown(self) -> None:
        if self.console:
            self.console.stop()
        if self._loop and self._loop.is_running():
            async def stop() -> None:
                await self.heartbeat.stop()
            asyncio.run_coroutine_threadsafe(stop(), self._loop)
            self._loop.call_soon_threadsafe(self._loop.stop)
        log.info("hclaw 已退出，记忆条目 %d 条", self.memory.stats().get("count", 0))


def build(config: Optional[Config] = None) -> HclawApp:
    apply_utf8_console()
    cfg = config or Config.load()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s · %(message)s",
        datefmt="%H:%M:%S",
    )
    return HclawApp(cfg)
