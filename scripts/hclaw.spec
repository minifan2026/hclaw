# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 配置：单文件/目录模式共用
# 关键点：
#   1. 把 UI 资源与人格文件打进包（package-data 对 PyInstaller 无效，必须显式 datas）
#   2. 显式排除重量级科学计算栈 —— 老机型无 AVX，numpy 之类一加载就 Illegal Instruction
#   3. lupa / pywebview 为可选依赖，缺失不报错（hiddenimports 只尝试收集）

import os
from pathlib import Path

ROOT = Path(os.getcwd())

datas = [
    (str(ROOT / "hclaw" / "ui" / "assets"), "hclaw/ui/assets"),
    (str(ROOT / "hclaw" / "persona" / "builtin"), "hclaw/persona/builtin"),
]
for extra in ("skills", "plugins", "third_party"):
    if (ROOT / extra).exists():
        datas.append((str(ROOT / extra), extra))

hiddenimports = []
for mod in ("lupa", "webview"):
    try:
        __import__(mod)
        hiddenimports.append(mod)
    except ImportError:
        pass

excludes = [
    "numpy", "pandas", "scipy", "matplotlib", "torch", "tensorflow",
    "tkinter", "PIL", "pytest", "IPython",
]

a = Analysis(
    [str(ROOT / "scripts" / "entry.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="hclaw",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    icon=None,
)
