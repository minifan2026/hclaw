"""检查点快照 —— 养成状态可逆。

快照内容（manifest + payload）：
    state/sessions.json        会话与人格状态
    memory.jsonl               记忆库
    ui-overrides/              Agent 运行时写下的 UI 覆盖
    skills/                    技能库（可选）

恢复语义：restore 是本机热恢复（运行中直接换内存/换文件），不重启进程；
migrate 打包成 zip，换机器解压即可续养成。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class Snapshot:
    tag: str
    created_at: float
    path: Path
    files: List[str] = field(default_factory=list)
    manifest: Dict = field(default_factory=dict)

    def to_dict(self) -> Dict:
        return {"tag": self.tag, "created_at": self.created_at,
                "path": str(self.path), "files": self.files,
                "manifest": self.manifest}


class CheckpointStore:
    def __init__(self, root: Path, sources: Optional[Dict[str, Path]] = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.sources = sources or {}

    # ---------------- 采集 ----------------
    def snapshot(self, tag: Optional[str] = None, state: Optional[Dict] = None) -> Snapshot:
        tag = tag or time.strftime("snap-%Y%m%d-%H%M%S")
        dest = self.root / tag
        if dest.exists():
            raise FileExistsError(f"快照 {tag} 已存在，请换一个 tag")
        payload = dest / "payload"
        payload.mkdir(parents=True)

        files: List[str] = []
        for name, src in self.sources.items():
            src = Path(src)
            if not src.exists():
                continue
            target = payload / name
            if src.is_dir():
                shutil.copytree(src, target)
                files += [str(p.relative_to(payload)) for p in sorted(target.rglob("*")) if p.is_file()]
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
                files.append(name)

        if state is not None:
            sp = payload / "state" / "live.json"
            sp.parent.mkdir(parents=True, exist_ok=True)
            sp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            files.append("state/live.json")

        manifest = {
            "tag": tag,
            "created_at": time.time(),
            "creator": "hclaw-checkpoint",
            "version": 1,
            "checksums": {},
            "files": files,
        }
        for rel in files:
            p = payload / rel
            if p.is_file():
                manifest["checksums"][rel] = _sha256(p)
        (dest / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return Snapshot(tag=tag, created_at=manifest["created_at"], path=dest,
                        files=files, manifest=manifest)

    # ---------------- 查询 ----------------
    def list(self) -> List[Snapshot]:
        out: List[Snapshot] = []
        for d in sorted(self.root.iterdir()):
            mf = d / "manifest.json"
            if d.is_dir() and mf.exists():
                m = json.loads(mf.read_text(encoding="utf-8"))
                out.append(Snapshot(tag=m["tag"], created_at=m["created_at"],
                                    path=d, files=m.get("files", []), manifest=m))
        return out

    def verify(self, tag: str) -> bool:
        """校验快照完整性，任何文件哈希不符即视为损坏。"""
        dest = self.root / tag
        mf = dest / "manifest.json"
        if not mf.exists():
            return False
        m = json.loads(mf.read_text(encoding="utf-8"))
        for rel, digest in m.get("checksums", {}).items():
            p = dest / "payload" / rel
            if not p.exists() or _sha256(p) != digest:
                return False
        return True

    # ---------------- 恢复 ----------------
    def restore(self, tag: str, on_restore: Optional[Callable[[Dict], None]] = None) -> Dict[str, str]:
        """把快照回灌到 sources 指定位置；返回 {name: 目标路径}。"""
        dest = self.root / tag
        if not self.verify(tag):
            raise ValueError(f"快照 {tag} 缺失或校验失败，拒绝恢复")
        payload = dest / "payload"
        restored: Dict[str, str] = {}
        for name, target in self.sources.items():
            src = payload / name
            if not src.exists():
                continue
            target = Path(target)
            if src.is_dir():
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(src, target)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
            restored[name] = str(target)
        live = payload / "state" / "live.json"
        if on_restore and live.exists():
            on_restore(json.loads(live.read_text(encoding="utf-8")))
        return restored

    def migrate(self, tag: str, out: Optional[Path] = None) -> Path:
        """打包成单文件 zip，换机器续养成。"""
        dest = self.root / tag
        if not dest.exists():
            raise FileNotFoundError(tag)
        out = Path(out) if out else self.root / f"{tag}.hclaw.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(dest.rglob("*")):
                if p.is_file():
                    zf.write(p, p.relative_to(dest))
        return out

    def prune(self, keep: int = 5) -> List[str]:
        snaps = self.list()
        removed = []
        for s in snaps[:-keep] if keep > 0 else []:
            shutil.rmtree(s.path, ignore_errors=True)
            removed.append(s.tag)
        return removed
