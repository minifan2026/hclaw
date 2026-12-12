"""命令行入口：python -m hclaw <command>。"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

from . import __version__
from .config import Config, apply_utf8_console
from .core.orchestrator import Orchestrator
from .core.runtime_adapter import LocalEchoRuntime
from .ext.memory import QwenPawMemory
from .protocol.messages import Envelope, Kind, Message, Role


def _out(*args: Any) -> None:
    print(*args)


# --------------------------------------------------------------------------
# 子命令
# --------------------------------------------------------------------------
def cmd_version(_: argparse.Namespace) -> int:
    _out(f"hclaw {__version__} · Windows 优先 / 中文原生 / 本地化桌面智能体工作台")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = Config.load()
    rows: List[tuple] = []

    def add(name: str, ok: bool, detail: str) -> None:
        rows.append((name, "OK" if ok else "注意", detail))

    add("Python", sys.version_info >= (3, 10), f"{sys.version.split()[0]}")
    add("操作系统", True, sys.platform)
    add("数据目录", cfg.data_dir.exists(), str(cfg.data_dir))
    add("绑定地址", cfg.network.host not in ("0.0.0.0", "*") or cfg.network.allow_lan,
        f"{cfg.network.host}:{cfg.network.port}")
    try:
        import lupa  # noqa: F401
        add("Lua (lupa)", True, "已安装，原生 Lua 扩展可用")
    except ImportError:
        add("Lua (lupa)", False, "未安装：pip install lupa>=2.0")
    try:
        import webview  # noqa: F401
        add("WebView (pywebview)", True, "已安装")
    except ImportError:
        add("WebView (pywebview)", False, "未安装：pip install pywebview（缺省回落浏览器）")
    mem = QwenPawMemory(cfg.memory_path)
    add("记忆库", True, f"{len(mem.items)} 条")

    from .core.runtime_adapter import OllamaRuntime
    probe = OllamaRuntime(model=cfg.llm_model, base_url=cfg.llm_base_url)
    if probe.available():
        names = probe.models()
        add("Ollama", probe.has_model(), f"已连接 {cfg.llm_base_url}；模型：{'、'.join(names) or '无'}")
    else:
        add("Ollama", False, f"连不上 {cfg.llm_base_url}（ollama serve 未启动？）")

    width = max(len(r[0]) for r in rows) + 2
    for name, status, detail in rows:
        _out(f"{name.ljust(width)} [{status}] {detail}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .app import build

    cfg = Config.load()
    if args.host:
        cfg.network.host = args.host
    if args.port:
        cfg.network.port = args.port
    if args.allow_lan:
        cfg.network.allow_lan = True
    if args.persona:
        cfg.persona = args.persona
    if getattr(args, "runtime", None):
        cfg.runtime = args.runtime
    if getattr(args, "model", None):
        cfg.llm_model = args.model
    if getattr(args, "ollama", None):
        cfg.llm_base_url = args.ollama
    cfg.network.validate()

    app = build(cfg)
    url = app.serve(block=not args.headless, open_ui=not args.headless)
    _out(f"控制台：{url}?token={cfg.network.token}")
    if cfg.network.host not in ("127.0.0.1", "localhost"):
        _out("⚠ 当前处于局域网/外网暴露模式，请确认防火墙与 token 未外泄。")
    try:
        if args.headless:
            import time
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        app.shutdown()
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    """离线演示：完整跑一遍调度、熔断、终止协议与快照。"""
    apply_utf8_console()
    cfg = Config.load()
    cfg.skills_dir = Path("skills") if Path("skills").exists() else None
    orch = Orchestrator(config=cfg, runtime=LocalEchoRuntime(persona="阿罗"))

    async def play() -> None:
        sess = orch.create_session("alo", {"demo": "1"})
        _out(f"── 演示会话 {sess.id} ──")

        cases = ["你好，帮我把下载目录里的文档按月份归档",
                 "ping",
                 "/skill 文件整理",
                 "你好，帮我把下载目录里的文档按月份归档",   # 重复 2
                 "你好，帮我把下载目录里的文档按月份归档",   # 重复 3
                 "你好，帮我把下载目录里的文档按月份归档"]   # 重复 4 → 环路闸熔断
        for i, text in enumerate(cases, 1):
            r = await orch.dispatch(Envelope(session_id=sess.id,
                                             message=Message(role=Role.USER, content=text)))
            flag = f"blocked={r.blocked}" if r.blocked else "ok"
            _out(f"[{i}] {text[:22]:<24} → {r.text()[:48]:<50} ({flag}, {r.elapsed_ms}ms)")
            if r.blocked:
                orch.breaker.reset(sess.id)   # 演示完立刻复位，便于继续

        r = await orch.dispatch(Envelope(session_id=sess.id, message=Message(
            role=Role.USER, content=f"停一下 !{sess.id}!")))
        _out(f"[x] 终止协议 → {r.text()} state={orch.sessions[sess.id].state.value}")

    asyncio.run(play())
    _out("\n运行态：" + json.dumps(orch.state_snapshot(), ensure_ascii=False)[:220] + "…")
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    """一次性提问：走完整调度链路，用来验证模型后端是否真的通。"""
    from .core.orchestrator import Orchestrator
    from .core.runtime_adapter import OllamaRuntime, get_runtime
    from .persona.dsl import load_builtin

    cfg = Config.load()
    cfg.runtime = args.runtime or "ollama"
    cfg.llm_model = args.model or cfg.llm_model
    persona = load_builtin(cfg.persona)

    if cfg.runtime == "ollama":
        rt = OllamaRuntime(model=cfg.llm_model, base_url=cfg.llm_base_url,
                           system_prompt=persona.system_prompt,
                           timeout_s=cfg.llm_timeout_s, temperature=cfg.llm_temperature)
        if not rt.available():
            _out(f"Ollama 不可达：{cfg.llm_base_url}（先运行 ollama serve）")
            return 2
        if not rt.has_model():
            _out(f"模型 {cfg.llm_model} 不存在，现有：{'、'.join(rt.models())}")
            return 2
    else:
        rt = get_runtime(cfg.runtime, lua=None, persona=persona.name)

    orch = Orchestrator(config=cfg, runtime=rt)
    sess = orch.create_session(persona.id)
    env = Envelope(session_id=sess.id, message=Message(role=Role.USER, content=args.text))
    r = asyncio.run(orch.dispatch(env))
    _out(r.text())
    if args.verbose:
        _out(f"[runtime={rt.name} model={cfg.llm_model} {r.elapsed_ms}ms blocked={r.blocked}]")
    return 0 if not r.blocked else 1


def cmd_snapshot(args: argparse.Namespace) -> int:
    from .checkpoint_setup import build_store

    store = build_store()
    snap = store.snapshot(tag=args.tag)
    _out(f"快照已生成：{snap.tag}（{len(snap.files)} 个文件）→ {snap.path}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    from .checkpoint_setup import build_store

    store = build_store()
    restored = store.restore(args.tag)
    _out(f"已恢复快照 {args.tag}：" + ", ".join(f"{k}→{v}" for k, v in restored.items()))
    return 0


def cmd_snapshots(_: argparse.Namespace) -> int:
    from .checkpoint_setup import build_store

    store = build_store()
    snaps = store.list()
    if not snaps:
        _out("（暂无快照）")
        return 0
    for s in snaps:
        _out(f"{s.tag}  {len(s.files)} 文件  完整={'是' if store.verify(s.tag) else '否'}  {s.path}")
    return 0


def cmd_lua(args: argparse.Namespace) -> int:
    from .ext.lua_api import LuaHostAPI
    from .ext.lua_engine import LuaEngine, LuaUnavailable

    cfg = Config.load()
    api = LuaHostAPI(workspace=Path.cwd(), version=__version__)
    try:
        engine = LuaEngine(api)
    except LuaUnavailable as exc:
        _out(f"Lua 不可用：{exc}")
        return 2
    try:
        if args.file:
            result = engine.run_file(args.file)
        else:
            result = engine.execute(args.code or "return hclaw.version")
    except Exception as exc:  # noqa: BLE001
        _out(f"Lua 执行失败：{exc}")
        return 1
    _out(str(result))
    return 0


def cmd_memory(args: argparse.Namespace) -> int:
    cfg = Config.load()
    mem = QwenPawMemory(cfg.memory_path)
    if args.action == "add":
        item = mem.remember(args.text, namespace=args.namespace, importance=args.importance)
        _out(f"已写入：{item.id}")
    elif args.action == "search":
        for it in mem.recall(args.text, args.k):
            _out(f"[{it.importance:.2f}] ({it.namespace}) {it.text}")
    elif args.action == "stats":
        _out(json.dumps(mem.stats(), ensure_ascii=False, indent=2))
        _out("\n最相关摘要：\n" + mem.summary())
    return 0


def cmd_persona(args: argparse.Namespace) -> int:
    from .persona.dsl import list_builtin, load_builtin

    if args.list:
        _out("内置人格：" + "、".join(list_builtin()))
        return 0
    p = load_builtin(args.name)
    _out(json.dumps(p.to_dict(), ensure_ascii=False, indent=2))
    _out("\n系统提示词预览：\n" + p.system_prompt)
    return 0


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="hclaw", description="hclaw 桌面智能体工作台")
    sub = ap.add_subparsers(dest="cmd")

    sub.add_parser("version", help="查看版本").set_defaults(func=cmd_version)
    sub.add_parser("doctor", help="环境自检").set_defaults(func=cmd_doctor)

    sv = sub.add_parser("serve", help="启动控制台")
    sv.add_argument("--host", default=None)
    sv.add_argument("--port", type=int, default=None)
    sv.add_argument("--allow-lan", action="store_true")
    sv.add_argument("--persona", default=None)
    sv.add_argument("--headless", action="store_true", help="只起 HTTP，不弹窗口")
    sv.add_argument("--runtime", default=None, choices=["local", "ollama", "hermes"])
    sv.add_argument("--model", default=None, help="Ollama 模型名，如 qwen2.5:7b-instruct")
    sv.add_argument("--ollama", default=None, help="Ollama 地址，默认 http://127.0.0.1:11434")
    sv.set_defaults(func=cmd_serve)

    ak = sub.add_parser("ask", help="一次性提问，验证模型后端")
    ak.add_argument("text")
    ak.add_argument("--runtime", default=None, choices=["local", "ollama", "hermes"])
    ak.add_argument("--model", default=None)
    ak.add_argument("-v", "--verbose", action="store_true")
    ak.set_defaults(func=cmd_ask)

    sub.add_parser("demo", help="离线演示调度与熔断").set_defaults(func=cmd_demo)

    sp = sub.add_parser("snapshot", help="立即打检查点快照")
    sp.add_argument("--tag", default=None)
    sp.set_defaults(func=cmd_snapshot)

    rs = sub.add_parser("restore", help="恢复指定快照")
    rs.add_argument("tag")
    rs.set_defaults(func=cmd_restore)

    sub.add_parser("snapshots", help="列出快照").set_defaults(func=cmd_snapshots)

    lu = sub.add_parser("lua", help="执行 Lua 代码或脚本")
    lu.add_argument("code", nargs="?", default=None)
    lu.add_argument("--file", default=None)
    lu.set_defaults(func=cmd_lua)

    me = sub.add_parser("memory", help="记忆库操作")
    me.add_argument("action", choices=["add", "search", "stats"])
    me.add_argument("text", nargs="?", default="")
    me.add_argument("--namespace", default="default")
    me.add_argument("--importance", type=float, default=0.5)
    me.add_argument("-k", type=int, default=5)
    me.set_defaults(func=cmd_memory)

    pe = sub.add_parser("persona", help="查看人格定义")
    pe.add_argument("name", nargs="?", default="alo")
    pe.add_argument("--list", action="store_true")
    pe.set_defaults(func=cmd_persona)

    return ap


def main(argv: Optional[List[str]] = None) -> int:
    apply_utf8_console()
    ap = build_parser()
    args = ap.parse_args(argv)
    if not getattr(args, "cmd", None):
        ap.print_help()
        return 1
    return int(args.func(args) or 0)
