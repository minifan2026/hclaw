"""插件系统 —— 唯一能"持久化"改写界面的通道。

分工必须说清楚（这是方案里最容易含糊的地方）：

    Agent 运行时 UI 改写（ui/post）  临时生效，重启即还原
    插件 ui.overlay                  持久生效，随快照可回滚

插件包结构：
    plugins/<id>/
        plugin.json     manifest
        main.lua        可选，脚本入口
        ui.html         可选，界面覆盖（片段，注入到控制台右侧面板）
        skills/         可选，插件自带的技能

manifest 字段：
    id, name, version, description, author, entry, permissions[], enabled
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class Plugin:
    id: str
    name: str
    version: str = "0.1.0"
    description: str = ""
    author: str = ""
    entry: Optional[str] = None
    permissions: List[str] = field(default_factory=list)
    enabled: bool = False
    path: Optional[Path] = None
    ui_overlay: Optional[str] = None
    skills: List[str] = field(default_factory=list)
    loaded_at: Optional[float] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["path"] = str(self.path) if self.path else None
        return d


class PluginLoader:
    def __init__(self, plugins_dir: Path, lua: Any = None,
                 policy: Any = None, checkpoint: Any = None) -> None:
        self.dir = Path(plugins_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lua = lua
        self.policy = policy
        self.checkpoint = checkpoint
        self.plugins: Dict[str, Plugin] = {}

    # ---------------- 扫描 ----------------
    def scan(self) -> List[Plugin]:
        self.plugins.clear()
        for manifest in sorted(self.dir.glob("*/plugin.json")):
            try:
                raw = json.loads(manifest.read_text(encoding="utf-8"))
                p = Plugin(
                    id=str(raw["id"]),
                    name=str(raw.get("name", raw["id"])),
                    version=str(raw.get("version", "0.1.0")),
                    description=str(raw.get("description", "")),
                    author=str(raw.get("author", "")),
                    entry=raw.get("entry"),
                    permissions=[str(x) for x in raw.get("permissions", [])],
                    enabled=bool(raw.get("enabled", False)),
                    path=manifest.parent,
                    skills=[str(x) for x in raw.get("skills", [])],
                )
                ui = manifest.parent / str(raw.get("ui", "ui.html"))
                if ui.exists():
                    p.ui_overlay = ui.read_text(encoding="utf-8")
                self.plugins[p.id] = p
            except Exception as exc:  # noqa: BLE001
                broken = Plugin(id=manifest.parent.name, name=manifest.parent.name,
                                error=f"清单解析失败：{exc}", path=manifest.parent)
                self.plugins[broken.id] = broken
        return list(self.plugins.values())

    # ---------------- 启停 ----------------
    def enable(self, plugin_id: str) -> Plugin:
        p = self.plugins.get(plugin_id)
        if not p:
            raise KeyError(f"插件不存在：{plugin_id}")
        if p.error:
            raise ValueError(f"插件 {plugin_id} 无法启用：{p.error}")
        if p.entry and self.lua:
            entry = Path(p.path) / p.entry
            if entry.exists():
                self.lua.run_file(entry)
        p.enabled = True
        p.loaded_at = time.time()
        self._save_flag(p)
        return p

    def disable(self, plugin_id: str) -> Plugin:
        p = self.plugins[plugin_id]
        p.enabled = False
        p.ui_overlay = p.ui_overlay  # 保留内容，仅停止注入
        self._save_flag(p)
        return p

    def _save_flag(self, p: Plugin) -> None:
        mf = Path(p.path) / "plugin.json"
        raw = json.loads(mf.read_text(encoding="utf-8"))
        raw["enabled"] = p.enabled
        mf.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 安装 / 卸载 ----------------
    def install(self, src: Path) -> Plugin:
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(src)
        target = self.dir / src.name
        if target.exists():
            raise FileExistsError(f"插件目录已存在：{target}")
        if src.is_dir():
            shutil.copytree(src, target)
        else:
            target.mkdir(parents=True)
            shutil.copy2(src, target / src.name)
        self.scan()
        return self.plugins[target.name]

    def uninstall(self, plugin_id: str) -> bool:
        p = self.plugins.get(plugin_id)
        if not p or not p.path:
            return False
        shutil.rmtree(p.path, ignore_errors=True)
        self.plugins.pop(plugin_id, None)
        return True

    # ---------------- 界面 ----------------
    def overlays(self) -> List[Dict[str, Any]]:
        return [{"id": p.id, "name": p.name, "html": p.ui_overlay}
                for p in self.plugins.values() if p.enabled and p.ui_overlay]

    def backup(self) -> Optional[str]:
        if not self.checkpoint:
            return None
        snap = self.checkpoint.snapshot()
        return snap.tag
