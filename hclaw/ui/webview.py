"""WebView 控制台启动器。

优先 pywebview（Windows 走 Edge WebView2，无浏览器边框、像原生应用）；
未安装则回落到系统默认浏览器，功能一致，只是少了"窗口感"。
"""

from __future__ import annotations

import logging
import threading
import webbrowser
from typing import Any, Optional

log = logging.getLogger("hclaw.webview")


def launch(url: str, title: str = "hclaw 控制台", block: bool = True,
           width: int = 1180, height: int = 760, on_close: Optional[Any] = None) -> str:
    """返回实际使用的载体：webview | browser | none。"""
    try:
        import webview  # type: ignore
    except ImportError:
        log.warning("未安装 pywebview，回落到默认浏览器。安装：pip install pywebview")
        webbrowser.open(url)
        return "browser"

    try:
        window = webview.create_window(title, url, width=width, height=height,
                                       min_size=(880, 560), text_select=True)
        if on_close:
            window.events.closed += on_close

        def runner() -> None:
            webview.start()

        if block:
            runner()
        else:
            threading.Thread(target=runner, daemon=True, name="hclaw-webview").start()
        return "webview"
    except Exception as exc:  # noqa: BLE001
        log.warning("WebView2 不可用（%s），回落到浏览器", exc)
        webbrowser.open(url)
        return "browser"
