"""运行时配置：全部字段有安全默认值，缺文件也能跑。"""

from __future__ import annotations

import json
import os
import secrets
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_NAME = "hclaw"


def default_data_dir() -> Path:
    """数据目录：HCLAW_HOME 优先（绿色便携 / 多实例隔离），否则 LOCALAPPDATA。"""
    env = os.environ.get("HCLAW_HOME")
    if env:
        return Path(env)
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "hclaw"


@dataclass
class NetworkConfig:
    """网络双模式。default 必须落在回环地址上。"""

    host: str = "127.0.0.1"
    port: int = 8787
    token: str = ""
    allow_lan: bool = False          # 显式开关，打开才允许 0.0.0.0
    cors: List[str] = field(default_factory=list)

    def validate(self) -> None:
        host = self.host.strip()
        if host in ("0.0.0.0", "*") and not self.allow_lan:
            raise ValueError(
                "拒绝启动：bind 到 0.0.0.0 属于局域网/外网暴露模式，"
                "请显式设置 network.allow_lan=true 并确认已配置 token。"
            )
        if self.allow_lan and not self.token:
            self.token = secrets.token_urlsafe(24)
        if not self.token:
            self.token = secrets.token_urlsafe(24)


@dataclass
class QuotaConfig:
    """多 Agent 管控配额，防止失控。"""

    max_subagents_per_session: int = 4
    max_depth: int = 3
    max_turns_per_session: int = 60
    max_loop_repeats: int = 3
    max_agent_steps: int = 4          # 单轮 Agent 循环最大步数（think→tool→observe）
    heartbeat_interval_s: float = 5.0
    heartbeat_timeout_s: float = 30.0
    mq_rate_limit_per_s: float = 40.0


@dataclass
class Config:
    data_dir: Path = field(default_factory=default_data_dir)
    workspace_dir: Path = field(default_factory=lambda: Path.cwd())
    persona: str = "alo"
    skills_dir: Optional[Path] = None
    network: NetworkConfig = field(default_factory=NetworkConfig)
    quota: QuotaConfig = field(default_factory=QuotaConfig)
    runtime: str = "auto"             # auto | local | ollama | hermes
    agent_loop: bool = True           # 有 complete() 的后端默认走 Agent 循环
    llm_model: str = "qwen2.5:7b-instruct"
    llm_base_url: str = "http://127.0.0.1:11434"
    llm_timeout_s: float = 120.0
    llm_temperature: float = 0.7
    lua_enabled: bool = True
    voice_enabled: bool = False
    log_level: str = "INFO"
    theme: str = "dark"               # dark | light | auto
    memory_backend: str = "qwenpaw"   # qwenpaw | simple | off

    # ---------------- 路径 ----------------
    @property
    def state_dir(self) -> Path:
        return self.data_dir / "state"

    @property
    def snapshot_dir(self) -> Path:
        return self.data_dir / "checkpoints"

    @property
    def memory_path(self) -> Path:
        return self.data_dir / "memory.jsonl"

    @property
    def ui_override_dir(self) -> Path:
        return self.data_dir / "ui-overrides"

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.state_dir, self.snapshot_dir, self.ui_override_dir):
            p.mkdir(parents=True, exist_ok=True)

    # ---------------- 读写 ----------------
    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Config":
        cfg = cls()
        if path is None:
            path = cfg.data_dir / "config.json"
        if path and Path(path).exists():
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
            cfg = cls.from_dict(raw)
        # 技能库位置：优先配置显式指定，其次当前目录 skills/，再包内 skills/（打包后），最后数据目录
        if cfg.skills_dir is None:
            from .paths import resource_path

            for cand in (Path(cfg.workspace_dir) / "skills",
                         resource_path("skills"),
                         cfg.data_dir / "skills"):
                if cand.exists():
                    cfg.skills_dir = cand
                    break
        cfg.network.validate()
        cfg.ensure_dirs()
        return cfg

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Config":
        cfg = cls()
        for key, value in raw.items():
            if key == "network" and isinstance(value, dict):
                cfg.network = NetworkConfig(**value)
            elif key == "quota" and isinstance(value, dict):
                cfg.quota = QuotaConfig(**value)
            elif key in ("data_dir", "workspace_dir", "skills_dir"):
                setattr(cfg, key, Path(value) if value else None)
            elif hasattr(cfg, key):
                setattr(cfg, key, value)
        return cfg

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for k in ("data_dir", "workspace_dir", "skills_dir"):
            if d.get(k) is not None:
                d[k] = str(d[k])
        return d

    def save(self, path: Optional[Path] = None) -> Path:
        path = Path(path) if path else self.data_dir / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return path


def apply_utf8_console() -> None:
    """Windows 控制台默认 cp936，中文日志会炸，这里统一 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
