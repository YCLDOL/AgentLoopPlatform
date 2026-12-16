"""AgentLoopPlatform v2.8.1 入口：pywebview + 系统 WebView2 网页前端。

Qt 版 app.py 保留为回退，不删。引擎 engine.py 不变（仅 v2.8 补了
run_task 从 running 恢复的最小修复），桥接见 bridge.py。
"""
import sys
from pathlib import Path

import engine
from bridge import Bridge


def _frontend_path():
    # PyInstaller --add-data "web-ui;web-ui" 时在 _MEIPASS 下
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        p = Path(meipass) / "web-ui" / "index.html"
        if p.exists():
            return p
    return Path(__file__).resolve().parent / "web-ui" / "index.html"


def main():
    try:
        import webview
    except ImportError:
        print("缺少 pywebview：py -m pip install pywebview", file=sys.stderr)
        return 2
    bridge = Bridge()
    bridge.reconcile()  # 启动对账：失联 running 标 interrupted、inbox 恢复
    bridge.set_frontend_path(_frontend_path())  # 设置独立窗口同文件 ?view=settings
    window = webview.create_window(
        "AgentLoopPlatform",
        url=str(_frontend_path()),
        js_api=bridge,
        width=1280, height=800, min_size=(900, 600),
    )
    bridge.set_window(window)
    # gui=None 时 Windows 自动选 Edge WebView2（Win11 自带 Runtime）
    webview.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
