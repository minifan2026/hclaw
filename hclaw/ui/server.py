"""Windows 原生控制台 —— 标准库 HTTP 服务，零第三方依赖。

为什么不用 FastAPI：hclaw 要能在无 AVX、无网络的机器上双击就跑，
httptools / pydantic 这些轮子在老机器上全是雷。这里只用
http.server + SSE + 手写路由，单文件可控。

接口（除首页与静态资源外全部强制 token 鉴权）：
    GET  /                       控制台页面
    GET  /api/state              运行态快照
    POST /api/session            新建会话 {persona?}
    POST /api/chat               发送消息 {session, text}
    POST /api/session/action     会话控制 {session, action}
    GET  /api/events             SSE 事件流
    GET  /api/memory?q=&k=       记忆检索
    POST /api/ui/patch           Agent 运行时改写界面（临时生效）
    POST /api/snapshot           立即打快照
    GET  /api/skills             技能清单
"""

from __future__ import annotations

import asyncio
import json
import logging
import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from ..config import Config
from ..core.orchestrator import Orchestrator
from ..paths import resource_path
from ..protocol.messages import Envelope, Kind, Message, Role

log = logging.getLogger("hclaw.ui")
ASSETS = resource_path("hclaw", "ui", "assets")


class RuntimeUI:
    """界面状态：临时覆盖（内存，重启即失效）+ 插件覆盖（持久）。"""

    def __init__(self, plugins: Any = None) -> None:
        self.ephemeral: Dict[str, Any] = {"html": "", "updated_at": 0.0, "source": ""}
        self.patches = 0
        self.plugins = plugins
        self._lock = threading.Lock()

    def patch(self, html: str, meta: Optional[Dict[str, Any]] = None) -> bool:
        with self._lock:
            self.ephemeral = {
                "html": html,
                "updated_at": time.time(),
                "source": (meta or {}).get("source", "agent"),
            }
            self.patches += 1
        return True

    def reset(self) -> None:
        with self._lock:
            self.ephemeral = {"html": "", "updated_at": 0.0, "source": ""}

    def overlays(self) -> List[Dict[str, Any]]:
        return self.plugins.overlays() if self.plugins else []

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {"ephemeral": self.ephemeral, "patches": self.patches,
                    "overlays": self.overlays()}


class ConsoleServer:
    def __init__(self, orchestrator: Orchestrator, config: Config,
                 plugins: Any = None, checkpoint: Any = None, memory: Any = None,
                 app: Any = None) -> None:
        self.orch = orchestrator
        self.config = config
        self.app = app
        self.plugins = plugins
        self.checkpoint = checkpoint
        self.memory = memory
        self.ui_state = RuntimeUI(plugins)
        self.subscribers: List[queue.Queue] = []
        self._sub_lock = threading.Lock()
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.loop: Any = None
        self.started_at = time.time()
        self.on_shutdown: Any = None
        orchestrator.sinks.append(self._fanout)

    # ---------------- 事件扇出 ----------------
    def _fanout(self, payload: Dict[str, Any]) -> None:
        with self._sub_lock:
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                self.subscribers.remove(q)

    def sse_subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=512)
        with self._sub_lock:
            self.subscribers.append(q)
        return q

    def sse_unsubscribe(self, q: queue.Queue) -> None:
        with self._sub_lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    # ---------------- 生命周期 ----------------
    def start(self) -> str:
        host, port = self.config.network.host, self.config.network.port
        handler = self._make_handler()
        self.httpd = ThreadingHTTPServer((host, port), handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       name="hclaw-http", daemon=True)
        self.thread.start()
        bound_host, bound_port = self.httpd.server_address[:2]
        url = f"http://{host}:{bound_port}"
        log.info("控制台已启动：%s（端口 %s，模式：%s）", url, bound_port,
                 "局域网/外网" if host not in ("127.0.0.1", "localhost") else "本机独占")
        return url

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        if self.thread:
            self.thread.join(timeout=3)
            self.thread = None

    # ---------------- 业务动作 ----------------
    def _dispatch(self, session_id: str, text: str) -> Dict[str, Any]:
        import asyncio

        env = Envelope(session_id=session_id,
                       message=Message(role=Role.USER, kind=Kind.TEXT, content=text))
        if self.loop is None:
            result = asyncio.run(self.orch.dispatch(env))
        else:
            fut = asyncio.run_coroutine_threadsafe(self.orch.dispatch(env), self.loop)
            result = fut.result(timeout=300)
        return {
            "session": session_id,
            "state": self.orch.sessions[session_id].state.value,
            "replies": [m.to_dict() for m in result.replies],
            "blocked": result.blocked,
            "spawned": result.spawned,
            "steps": result.steps,
            "elapsed_ms": result.elapsed_ms,
            "text": result.text(),
        }

    def state_payload(self) -> Dict[str, Any]:
        payload = self.orch.state_snapshot()
        payload["ui"] = self.ui_state.snapshot()
        payload["memory"] = self.memory.stats() if self.memory else None
        payload["uptime_s"] = round(time.time() - self.started_at, 1)
        payload["bind"] = {"host": self.config.network.host, "port": self.config.network.port,
                           "allow_lan": self.config.network.allow_lan}
        return payload

    # ---------------- 路由 ----------------
    def _make_handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "hclaw-console/0.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                log.debug("http %s", fmt % args)

            # ---------- 工具 ----------
            def _json(self, obj: Any, code: int = 200) -> None:
                body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _error(self, msg: str, code: int = 400) -> None:
                self._json({"ok": False, "error": msg}, code)

            def _auth(self, query: Dict[str, List[str]]) -> bool:
                token = server.config.network.token
                given = (self.headers.get("X-HCLaw-Token") or
                         (query.get("token") or [""])[0] or
                         self._cookie("hclaw_token"))
                if given != token:
                    self._error("token 校验失败：请携带 X-HCLaw-Token 头或 ?token=", 401)
                    return False
                return True

            def _cookie(self, name: str) -> str:
                raw = self.headers.get("Cookie") or ""
                for part in raw.split(";"):
                    if "=" in part:
                        k, v = part.strip().split("=", 1)
                        if k == name:
                            return v
                return ""

            def _body(self) -> Dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if not length:
                    return {}
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                    return data if isinstance(data, dict) else {}
                except json.JSONDecodeError:
                    return {}

            def _html(self, text: str, code: int = 200) -> None:
                body = text.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            # ---------- GET ----------
            def do_GET(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                q = parse_qs(u.query)
                path = u.path

                if path in ("/", "/index.html"):
                    page = (ASSETS / "index.html").read_text(encoding="utf-8")
                    page = page.replace("{{TOKEN}}", server.config.network.token)
                    self._html(page)
                    return
                if path.startswith("/assets/"):
                    f = ASSETS / path[len("/assets/"):]
                    if not f.exists() or f.is_dir():
                        self._error("资源不存在", 404)
                        return
                    body = f.read_bytes()
                    ctype = "text/css" if f.suffix == ".css" else (
                        "application/javascript" if f.suffix == ".js" else "application/octet-stream")
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if not self._auth(q):
                    return

                if path == "/api/state":
                    self._json(server.state_payload())
                    return
                if path == "/api/skills":
                    skills = [s.to_dict() for s in server.orch.registry.skills.skills.values()]
                    self._json({"ok": True, "skills": skills})
                    return
                if path == "/api/memory":
                    query = (q.get("q") or [""])[0]
                    k = int((q.get("k") or ["5"])[0])
                    if not server.memory:
                        self._json({"ok": False, "error": "记忆模块未接入"})
                        return
                    items = server.memory.recall(query, k) if query else []
                    self._json({"ok": True, "items": [i.to_dict() for i in items],
                                "backend": getattr(server.memory, "kind", "qwenpaw")})
                    return
                if path == "/api/memory/list":
                    if not server.memory:
                        self._json({"ok": False, "error": "记忆模块未接入"})
                        return
                    limit = int((q.get("limit") or ["40"])[0])
                    ns = (q.get("namespace") or [None])[0]
                    self._json({"ok": True,
                                "items": server.memory.items_page(limit, ns),
                                "stats": server.memory.stats()})
                    return
                if path == "/api/settings":
                    self._json({"ok": True, **(server.app.settings_payload() if server.app
                                else {"settings": server.config.to_dict()})})
                    return
                if path == "/api/models":
                    self._json(server.app.models() if server.app
                               else {"ok": False, "error": "app 未注入"})
                    return
                if path == "/api/session/history":
                    sid = (q.get("session") or [""])[0]
                    sess = server.orch.sessions.get(sid)
                    if not sess:
                        self._json({"ok": False, "error": "会话不存在", "history": []}, 404)
                        return
                    self._json({"ok": True, "session": sess.to_dict(), "history": sess.history})
                    return
                if path == "/api/agents":
                    self._json(server.orch.agents_payload())
                    return
                if path == "/api/events":
                    self._sse()
                    return
                self._error("未知接口", 404)

            def _sse(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                q = server.sse_subscribe()
                try:
                    self.wfile.write(b": connected\n\n")
                    self.wfile.flush()
                    while True:
                        try:
                            evt = q.get(timeout=15)
                            data = json.dumps(evt, ensure_ascii=False, default=str)
                            self.wfile.write(f"event: {evt.get('type', 'message')}\ndata: {data}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    server.sse_unsubscribe(q)

            # ---------- POST ----------
            def do_POST(self) -> None:  # noqa: N802
                u = urlparse(self.path)
                q = parse_qs(u.query)
                if not self._auth(q):
                    return
                body = self._body()
                path = u.path

                if path == "/api/session":
                    persona = str(body.get("persona") or server.config.persona)
                    sess = server.orch.create_session(persona, {"source": "console"})
                    self._json({"ok": True, "session": sess.to_dict()})
                    return

                if path == "/api/chat":
                    sid = str(body.get("session") or "")
                    text = str(body.get("text") or "")
                    if not sid or not text:
                        self._error("缺少 session 或 text")
                        return
                    if sid not in server.orch.sessions:
                        self._error(f"会话不存在：{sid}", 404)
                        return
                    try:
                        self._json({"ok": True, **server._dispatch(sid, text)})
                    except Exception as exc:  # noqa: BLE001
                        self._error(f"调度失败：{exc}", 500)
                    return

                if path == "/api/session/action":
                    sid = str(body.get("session") or "")
                    action = str(body.get("action") or "")
                    try:
                        if action == "pause":
                            server.orch.pause(sid)
                        elif action == "resume":
                            server.orch.resume(sid)
                        elif action == "terminate":
                            server.orch.terminate(sid, "user")
                        else:
                            self._error(f"未知动作：{action}")
                            return
                        self._json({"ok": True, "session": server.orch.sessions[sid].to_dict()
                                    if sid in server.orch.sessions else {"id": sid, "state": "terminated"}})
                    except Exception as exc:  # noqa: BLE001
                        self._error(str(exc), 400)
                    return

                if path == "/api/settings":
                    if not server.app:
                        self._error("app 未注入，无法写设置", 503)
                        return
                    try:
                        self._json(server.app.apply_settings(body))
                    except Exception as exc:  # noqa: BLE001
                        self._error(f"设置未生效：{exc}", 400)
                    return

                if path == "/api/agents":
                    label = str(body.get("label") or "").strip()
                    sess = server.orch.create_session(server.config.persona,
                                                      {"source": "console", "label": label})
                    self._json({"ok": True, "agent": sess.to_dict(), "id": sess.id})
                    return

                if path == "/api/agents/spawn":
                    parent = str(body.get("parent") or "")
                    task = str(body.get("task") or "")
                    role = str(body.get("role") or "helper")
                    if not parent or parent not in server.orch.sessions:
                        self._error("父 Agent 不存在，请先在当前会话里派生", 404)
                        return
                    if not task.strip():
                        self._error("任务描述为空")
                        return
                    loop = server.loop
                    if loop is None:
                        self._error("事件循环未就绪", 503)
                        return
                    try:
                        fut = asyncio.run_coroutine_threadsafe(
                            server.orch.spawn_agent(parent, task, role), loop)
                        child_id = fut.result(timeout=15)
                    except Exception as exc:  # noqa: BLE001
                        self._error(f"派生失败：{exc}", 400)
                        return
                    self._json({"ok": True, "child": child_id,
                                "agents": server.orch.agents_payload()})
                    return

                if path == "/api/agents/stop":
                    agent = str(body.get("agent") or "")
                    if agent not in server.orch.sessions:
                        self._error("Agent 不存在", 404)
                        return
                    try:
                        server.orch.terminate(agent, "user_stop")
                        self._json({"ok": True, "agents": server.orch.agents_payload()})
                    except Exception as exc:  # noqa: BLE001
                        self._error(str(exc), 400)
                    return

                if path == "/api/memory":
                    if not server.memory:
                        self._error("记忆模块未接入", 503)
                        return
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._error("记忆内容为空")
                        return
                    try:
                        item = server.memory.remember(
                            text,
                            namespace=str(body.get("namespace") or "default"),
                            tags=list(body.get("tags") or []),
                            importance=float(body.get("importance") or 0.5),
                            source=str(body.get("source") or "user"),
                        )
                        self._json({"ok": True, "item": item.to_dict()})
                    except Exception as exc:  # noqa: BLE001
                        self._error(f"写入失败：{exc}", 400)
                    return

                if path == "/api/memory/delete":
                    mid = str(body.get("id") or "")
                    if not server.memory or not server.memory.forget(mid):
                        self._error("条目不存在", 404)
                        return
                    self._json({"ok": True})
                    return

                if path == "/api/ui/patch":
                    html = str(body.get("html") or "")
                    if not html.strip():
                        self._error("html 为空")
                        return
                    server.ui_state.patch(html, {"source": body.get("source", "agent")})
                    server._fanout({"type": "ui.patch", "ts": time.time(),
                                    "html": html, "source": body.get("source", "agent")})
                    self._json({"ok": True, "ephemeral": True,
                                "note": "运行时覆盖仅本次有效，重启控制台即还原；持久化请走插件 ui.html"})
                    return

                if path == "/api/ui/reset":
                    server.ui_state.reset()
                    server._fanout({"type": "ui.reset", "ts": time.time()})
                    self._json({"ok": True})
                    return

                if path == "/api/snapshot":
                    if not server.checkpoint:
                        self._error("检查点未接入", 503)
                        return
                    snap = server.checkpoint.snapshot(state=server.orch.state_snapshot())
                    self._json({"ok": True, "snapshot": snap.to_dict()})
                    return

                if path == "/api/shutdown":
                    self._json({"ok": True, "note": "服务将在 1 秒内退出"})
                    if server.on_shutdown:
                        threading.Timer(1.0, server.on_shutdown).start()
                    return

                self._error("未知接口", 404)

        return Handler
