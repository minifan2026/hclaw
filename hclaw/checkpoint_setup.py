"""检查点存储的工厂：CLI 与 App 共用同一份快照源定义。"""

from __future__ import annotations

from pathlib import Path

from .config import Config
from .infra.checkpoint import CheckpointStore


def build_store(config: Config | None = None) -> CheckpointStore:
    cfg = config or Config.load()
    cfg.ensure_dirs()
    return CheckpointStore(
        cfg.snapshot_dir,
        sources={
            "config.json": cfg.data_dir / "config.json",
            "memory.jsonl": cfg.memory_path,
            "ui-overrides": cfg.ui_override_dir,
        },
    )
