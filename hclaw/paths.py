"""资源定位：源码运行与 PyInstaller 打包运行都要能找到同一份资源。

打包后（sys.frozen=True）资源被解压到 sys._MEIPASS，包内相对路径必须走这里解析，
否则 exe 一启动就找不到 assets / persona。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Union


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    """打包后是解压目录，源码运行时是仓库根（包所在目录的上一级）。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent.parent


def resource_path(*parts: str) -> Path:
    """返回包内资源绝对路径，例如 resource_path("hclaw", "ui", "assets")。"""
    return bundle_root().joinpath(*parts)


def data_home() -> Path:
    """用户数据根目录；打包后默认落在 exe 同级的 data/，便于绿色版拷走。"""
    import os

    env = os.environ.get("HCLAW_HOME")
    if env:
        return Path(env)
    from .config import default_data_dir

    return default_data_dir()
