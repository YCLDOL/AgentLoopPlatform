"""AgentLoopPlatform v3.3.1 入口：pywebview + 系统 WebView2 网页前端。

Qt 版 app.py 保留为回退，不删。引擎 engine.py 不变，桥接见 bridge.py。
v2.9：启动时把本进程加入 kill-on-close Job Object（Windows），平台退出
时系统终止员工进程树；主窗口关闭时若有任务在跑，先弹前端确认框。
"""
import sys
from pathlib import Path

import engine
from bridge import Bridge, set_kill_on_close_job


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
    # 先入 Job 再派任何子进程：员工进程默认继承 Job，平台退出时被系统
    # 一并终止，不留孤儿。失败只 log（bridge 内），不挡启动。
    set_kill_on_close_job()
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
    # 关窗确认：有任务在跑时 bridge 先取消关闭、弹前端圆角确认框，
    # 用户确认后回调 confirm_close 销毁窗口（见 bridge.handle_window_closing）
    try:
        window.events.closing += bridge.handle_window_closing
    except Exception as exc:
        print(f"[web_app] 关窗确认未挂上：{exc}", file=sys.stderr)
    # gui=None 时 Windows 自动选 Edge WebView2（Win11 自带 Runtime）
    webview.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
